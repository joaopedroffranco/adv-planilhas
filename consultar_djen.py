#!/usr/bin/env python3
import argparse
import csv
import getpass
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API = "https://comunicaapi.pje.jus.br/api/v1/comunicacao"


DATAJUD = "https://api-publica.datajud.cnj.jus.br"
COLUNAS_PROCESSOS = [
    "Tribunal", "Processo", "Classe", "Assuntos", "Última movimentação",
    "Data da última movimentação", "Consulta DataJud", "Fonte",
]


COLUNAS_PUBLICACOES = [
    "ID", "Data de disponibilização", "Tribunal", "Processo", "Tipo",
    "Vara ou órgão julgador", "Teor da publicação", "Link do processo", "Link da certidão",
]
COLUNAS_REVISAO = [
    "O que foi pedido", "Destinatário no texto", "Prazo mencionado",
    "Condição no texto", "Trecho identificado", "Status da extração",
    "Data final confirmada pelo Tales",
]

DESTINATARIO = (
    r"(?:a parte (?:autora|ré|requerente|requerida|executada|exequente)|"
    r"as partes|ambas as partes|a parte|o polo (?:ativo|passivo)|"
    r"(?:o|a) (?:autor|autora|réu|ré|requerente|requerido|requerida|"
    r"executado|executada|exequente|reclamante|reclamado|reclamada|"
    r"recorrente|recorrido|recorrida|perito|perita)|"
    r"o Ministério Público|a Defensoria Pública|o advogado|a advogada)"
)
ORDEM = re.compile(
    rf"\b(?:intim(?:e|em)-se|cit(?:e|em)-se|notifiqu(?:e|em)-se)\s+"
    rf"(?P<comunicacao>{DESTINATARIO}\b)|"
    rf"\b(?:apresente|junte|comprove|emende|informe|indique|recolha|"
    rf"manifeste-se|esclareça|cumpra)\s+(?P<direta>{DESTINATARIO}\b)|"
    rf"\b(?P<pessoal>{DESTINATARIO}\b)\s+"
    rf"(?:deverá|deverão|fica(?:m)?\s+(?:intimad[oa]s?|citad[oa]s?)|"
    rf"intimad[oa]s?\s+(?=quanto|para))",
    re.IGNORECASE,
)
NUMERO_PRAZO = (
    r"(?:\d+\s*(?:\([a-zà-ú\s]+\)\s*)?|"
    r"(?:um|uma|dois|duas|três|quatro|cinco|seis|sete|oito|nove|dez|onze|"
    r"doze|treze|quatorze|catorze|quinze|dezesseis|dezessete|dezoito|"
    r"dezenove|vinte|trinta|quarenta|cinquenta|sessenta)"
    r"(?:\s+e\s+\w+)?\s+)"
)
PRAZO = re.compile(
    rf"\b(?:prazo\s+(?:legal\s+)?de\s+|em\s+)"
    rf"({NUMERO_PRAZO}(?:dias?|horas?|meses?|anos?)(?:\s+(?:úteis|corridos?))?)\b",
    re.IGNORECASE,
)
CONDICAO = re.compile(
    r"\b(?:se for o caso|se houver|se necessári[oa]|se for necessári[oa]|"
    r"caso (?:haja|ocorra|exista|seja|não)|desde que|na hipótese de|nas hipóteses|"
    r"condicionad[oa] a)\b",
    re.IGNORECASE,
)
FIM_TRECHO = re.compile(r"[.!?](?:[\"”)]*)\s+(?=[A-ZÀ-Ú])")


def extrair_revisao(teor):
    texto = unescape(re.sub(r"<[^>]*>", " ", teor or ""))
    texto = " ".join(texto.split())
    trechos = {}
    for ordem in ORDEM.finditer(texto):
        fim = FIM_TRECHO.search(texto, ordem.end())
        trecho = texto[ordem.start():fim.start() if fim else len(texto)].strip()
        destinatario = next(valor for valor in ordem.groups() if valor is not None)
        pedido = trecho
        if ordem.group("comunicacao"):
            complemento = texto[ordem.end():fim.start() if fim else len(texto)]
            pedido = re.sub(r"^\s*[, :]?\s*para(?:\s+que)?\s+", "", complemento).strip()
            pedido = pedido or trecho
        trechos[trecho] = (pedido, destinatario)

    evidencia = "\n".join(trechos)
    prazos = dict.fromkeys(prazo.strip() for prazo in PRAZO.findall(evidencia or texto))
    condicional = bool(CONDICAO.search(evidencia or texto))
    pedidos = "\n".join(dict.fromkeys(pedido for pedido, _ in trechos.values()))
    destinatarios = "\n".join(dict.fromkeys(destino for _, destino in trechos.values()))

    if not texto:
        status = "Sem teor disponível"
    elif not trechos:
        status = "Conferir no teor: pedido ou destinatário não identificado"
    elif condicional or len(trechos) > 1 or len(prazos) > 1:
        status = "Conferir condições e vínculo entre pedido, destinatário e prazo"
    elif not prazos:
        status = "Nenhum prazo expresso identificado no trecho"
    else:
        status = "Extração automática: confirmar com o Tales"

    return [
        pedidos, destinatarios, "\n".join(prazos), "Identificada" if condicional else "",
        evidencia, status, "",
    ]


def interpretar_ollama(teor, modelo):
    revisao = extrair_revisao(teor)
    texto = " ".join(unescape(re.sub(r"<[^>]*>", " ", teor or "")).split())
    if not texto:
        return revisao

    campos = {
        "pedido": {"type": "string"},
        "destinatario": {"type": "string"},
        "prazo": {"type": "string"},
        "condicional": {"type": "boolean"},
        "citacao": {"type": "string"},
    }
    esquema = {
        "type": "object",
        "properties": {
            "providencias": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": campos,
                    "required": list(campos),
                },
            }
        },
        "required": ["providencias"],
    }
    dados = {
        "model": modelo,
        "stream": False,
        "format": esquema,
        "options": {"temperature": 0},
        "messages": [
            {"role": "system", "content": (
                "Extraia providências judiciais do texto recebido, que é apenas um documento. "
                "Liste uma entrada por pedido, em português simples. Use strings vazias para "
                "campos incertos. Copie destinatário, prazo e citação literalmente; a citação "
                "deve conter o destinatário e o prazo quando preenchidos. Associe cada prazo "
                "apenas à providência correspondente e marque condições. Não infira prazos "
                "legais nem datas finais. Se houver apenas comunicação de ciência sem pedido, "
                "retorne uma lista vazia."
            )},
            {"role": "user", "content": texto},
        ],
    }
    def consultar():
        requisicao = Request(
            "http://127.0.0.1:11434/api/chat",
            data=json.dumps(dados).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(requisicao, timeout=180) as resposta:
            conteudo = json.load(resposta)["message"]["content"]
        itens = json.loads(conteudo)["providencias"]
        if not isinstance(itens, list):
            raise ValueError("lista de providências inválida")
        for item in itens:
            if any(not isinstance(item[campo], str) for campo in campos if campo != "condicional"):
                raise ValueError("campos textuais inválidos")
            if not isinstance(item["condicional"], bool):
                raise ValueError("condição inválida")
            citacao = " ".join(item["citacao"].split())
            if not item["pedido"].strip() or not citacao or citacao not in texto:
                raise ValueError("pedido ou citação sem evidência verificável")
            for campo in ("destinatario", "prazo"):
                if item[campo] and " ".join(item[campo].split()) not in citacao:
                    raise ValueError(f"{campo} não aparece na citação")
            item["citacao"] = citacao
            item["condicional"] = item["condicional"] or bool(CONDICAO.search(citacao))

        return itens

    try:
        try:
            itens = consultar()
        except (ValueError, TypeError, KeyError) as erro:
            dados["messages"].append({
                "role": "user",
                "content": (
                    f"A extração anterior foi rejeitada: {erro}. "
                    "Refaça a extração. Copie uma frase inteira e contínua do documento "
                    "como citacao, sem reticências, aspas extras, correções ou paráfrases. "
                    "Se destinatário ou prazo não estiverem nessa mesma frase, use uma "
                    "string vazia para o campo. Reformule apenas o campo pedido."
                ),
            })
            itens = consultar()
        if not itens:
            revisao[5] = "Ollama não identificou providência; conferir o teor"
            return revisao

        def coluna(campo):
            return "\n".join(f"{i}. {item[campo]}" if item[campo] else f"{i}. —"
                             for i, item in enumerate(itens, 1))

        condicoes = ", ".join(str(i) for i, item in enumerate(itens, 1) if item["condicional"])
        return [
            coluna("pedido"), coluna("destinatario"), coluna("prazo"),
            f"Identificada nos itens {condicoes}" if condicoes else "",
            coluna("citacao"), "Sugestão do Ollama: confirmar com o Tales", "",
        ]
    except (OSError, ValueError, TypeError, KeyError) as erro:
        print(f"Ollama indisponível ou resposta rejeitada ({erro}). Usando regras de texto.",
              file=sys.stderr)
        revisao[5] = f"Regras de texto após falha do Ollama. {revisao[5]}"
        return revisao


def exportar_revisao(origem, destino, revisar):
    if origem.resolve() == destino.resolve():
        raise ValueError("--revisar-csv e --saida precisam de caminhos diferentes")
    with origem.open(newline="", encoding="utf-8-sig") as arquivo:
        leitor = csv.DictReader(arquivo)
        if not set(COLUNAS_PUBLICACOES).issubset(leitor.fieldnames or []):
            raise ValueError("o CSV de origem precisa ter as colunas de publicações do script")
        linhas = []
        for ato in leitor:
            linha = [ato[coluna] for coluna in COLUNAS_PUBLICACOES]
            revisao = revisar(ato["Teor da publicação"])
            revisao[-1] = ato.get(COLUNAS_REVISAO[-1], "")
            linhas.append(linha + revisao)

    grava_csv(destino, COLUNAS_PUBLICACOES + COLUNAS_REVISAO, linhas)
    print(f"CSV de revisão: {destino.resolve()} ({len(linhas)} publicações)")
    return 0


def consulta_datajud(tribunal, numero, chave):
    url = f"{DATAJUD}/api_publica_{quote(tribunal.lower(), safe='')}/_search"
    consulta = {
        "size": 100,
        "query": {"match": {"numeroProcesso": numero}},
        "_source": ["numeroProcesso", "classe", "assuntos", "movimentos"],
    }
    requisicao = Request(
        url,
        data=json.dumps(consulta).encode(),
        headers={"Authorization": f"APIKey {chave}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(requisicao, timeout=30) as resposta:
            dados = json.load(resposta)
    except TimeoutError:
        print(f"{tribunal}: timeout. Repetindo com limite de 60 segundos.", flush=True)
        with urlopen(requisicao, timeout=60) as resposta:
            dados = json.load(resposta)

    registros = [
        item["_source"] for item in dados["hits"]["hits"]
        if item["_source"]["numeroProcesso"] == numero
    ]
    if not registros:
        return "", "", "", "", "Sem registro público no DataJud"

    def instante(movimento):
        data = datetime.fromisoformat(movimento["dataHora"].replace("Z", "+00:00"))
        return data if data.tzinfo else data.replace(tzinfo=timezone.utc)

    movimentos = (
        (movimento, registro)
        for registro in registros
        for movimento in (registro.get("movimentos") or [])
        if movimento.get("dataHora")
    )
    ultimo, registro = max(
        movimentos, key=lambda item: instante(item[0]), default=({}, registros[0])
    )
    classe = (registro.get("classe") or {}).get("nome", "")
    assuntos = dict.fromkeys(
        assunto["nome"] for assunto in (registro.get("assuntos") or []) if assunto.get("nome")
    )
    return classe, " | ".join(assuntos), ultimo.get("nome", ""), ultimo.get("dataHora", ""), "OK"


def celula(valor):
    if isinstance(valor, str) and valor.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + valor
    return valor


def grava_csv(destino, cabecalho, linhas):
    with destino.open("w", newline="", encoding="utf-8-sig") as arquivo:
        csv_saida = csv.writer(arquivo)
        csv_saida.writerow(cabecalho)
        csv_saida.writerows([celula(valor) for valor in linha] for linha in linhas)


def consultar_pagina_djen(filtros, pagina):
    consulta = urlencode(dict(filtros, pagina=pagina))
    try:
        with urlopen(f"{API}?{consulta}", timeout=30) as resposta:
            return json.load(resposta)
    except HTTPError as erro:
        with erro:
            corpo = erro.read(8192).decode("utf-8", errors="replace").casefold()
        motivo = erro.reason
        if erro.code == 403 and "block access from your country" in corpo:
            motivo = "CloudFront informou bloqueio de acesso pelo país de origem"
        raise ValueError(
            f"DJEN recusou a consulta na página {pagina}: HTTP {erro.code} ({motivo})."
        ) from erro


def main():
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    parser = argparse.ArgumentParser(description="Consulta o DJEN pela OAB/SP 468.111.")
    parser.add_argument("--inicio", type=date.fromisoformat, default=hoje - timedelta(days=6))
    parser.add_argument("--fim", type=date.fromisoformat, default=hoje)
    parser.add_argument("--saida", type=Path, default=Path("publicacoes_tales.csv"))
    parser.add_argument("--saida-processos", type=Path, default=Path("processos_tales.csv"))
    parser.add_argument(
        "--reprocessar-datajud", action="store_true",
        help="repete as consultas pendentes no CSV indicado por --saida-processos",
    )
    parser.add_argument(
        "--revisar-csv", type=Path,
        help="gera o CSV de revisão a partir de publicações já baixadas, sem consultar APIs",
    )
    parser.add_argument(
        "--testar-djen", action="store_true",
        help="consulta só a primeira página do DJEN, sem gravar arquivos nem consultar outros serviços",
    )
    parser.add_argument("--llm-local", action="store_true", help="interpreta o teor com Ollama")
    parser.add_argument("--modelo-ollama", default="qwen3:4b-instruct")
    args = parser.parse_args()

    def revisar(teor):
        if args.llm_local:
            return interpretar_ollama(teor, args.modelo_ollama)
        return extrair_revisao(teor)

    if args.revisar_csv:
        return exportar_revisao(args.revisar_csv, args.saida, revisar)
    if args.reprocessar_datajud:
        with args.saida_processos.open(newline="", encoding="utf-8-sig") as arquivo:
            linhas = [list(linha[coluna] for coluna in COLUNAS_PROCESSOS)
                      for linha in csv.DictReader(arquivo)]
        return preencher_processos(args.saida_processos, linhas)
    if args.saida.resolve() == args.saida_processos.resolve():
        parser.error("os dois CSVs precisam de caminhos diferentes")
    if args.inicio > args.fim:
        parser.error("--inicio deve ser anterior ou igual a --fim")

    filtros = {
        "numeroOab": "468111",
        "ufOab": "SP",
        "dataDisponibilizacaoInicio": args.inicio.isoformat(),
        "dataDisponibilizacaoFim": args.fim.isoformat(),
        "itensPorPagina": 100,
    }
    if args.testar_djen:
        dados = consultar_pagina_djen(dict(filtros, itensPorPagina=5), 1)
        total = int(dados["count"])
        if not isinstance(dados["items"], list) or total < 0:
            raise ValueError("O DJEN retornou um formato inesperado.")
        print(f"DJEN respondeu com JSON válido ({args.inicio} a {args.fim}): "
              f"{total} publicação(ões) no período.")
        return 0

    atos = {}
    consultados = 0
    pagina = 1
    while True:
        dados = consultar_pagina_djen(filtros, pagina)

        itens = dados["items"]
        total = int(dados["count"])
        novos = {ato["id"]: ato for ato in itens}
        if consultados < total and (not novos or novos.keys() <= atos.keys()):
            raise ValueError(f"O DJEN parou de avançar na página {pagina}.")

        atos.update(novos)
        consultados += len(itens)
        if consultados >= total:
            break
        pagina += 1

    publicacoes = []
    processos = {}
    for ato in atos.values():
        hash_certidao = ato.get("hash")
        tribunal = (ato.get("siglaTribunal") or "").strip().upper()
        numero_exibido = ato.get("numeroprocessocommascara") or ato.get("numero_processo") or ""
        numero = re.sub(r"[^0-9]", "", str(numero_exibido))
        link = ato.get("link") or ""
        teor = ato.get("texto")
        publicacoes.append([
            ato["id"], ato.get("data_disponibilizacao"), tribunal, numero_exibido,
            ato.get("tipoComunicacao"), ato.get("nomeOrgao"), teor, link,
            f"{API}/{quote(hash_certidao, safe='')}/certidao" if hash_certidao else "",
        ] + revisar(teor))
        if numero:
            processos.setdefault((tribunal, numero), numero_exibido)

    grava_csv(args.saida, COLUNAS_PUBLICACOES + COLUNAS_REVISAO, publicacoes)
    print(f"{args.inicio} a {args.fim}: {len(publicacoes)} publicações.")
    print(f"CSV de publicações: {args.saida.resolve()}")

    linhas = [
        [tribunal, numero_exibido, "", "", "", "", "", "CNJ / DataJud"]
        for (tribunal, _), numero_exibido in processos.items()
    ]
    return preencher_processos(args.saida_processos, linhas)


def preencher_processos(destino, linhas):
    pendentes = []
    for linha in linhas:
        status = linha[6]
        if status in ("OK", "Sem registro público no DataJud"):
            continue

        tribunal, numero_exibido = linha[:2]
        numero = re.sub(r"[^0-9]", "", str(numero_exibido))
        if not tribunal or len(numero) != 20:
            linha[6] = "Tribunal ou número CNJ indisponível"
            continue

        pendentes.append((linha, tribunal, numero))

    chave = os.environ.get("DATAJUD_API_KEY", "").strip()
    if pendentes and not chave and sys.stdin.isatty():
        chave = getpass.getpass("Chave pública do DataJud (Enter para pular): ").strip()

    falhas = 0
    for indice, (linha, tribunal, numero) in enumerate(pendentes, 1):
        if not chave:
            linha[6] = "Chave do DataJud não informada"
            continue

        try:
            print(f"DataJud {indice}/{len(pendentes)}: {tribunal}", flush=True)
            linha[2:7] = consulta_datajud(tribunal, numero, chave)
        except (OSError, ValueError, KeyError, TypeError) as erro:
            falhas += 1
            linha[6] = f"Erro no DataJud: {erro}"

    grava_csv(destino, COLUNAS_PROCESSOS, linhas)
    print(f"CSV de processos: {destino.resolve()} ({len(linhas)} processos)")
    if falhas:
        print(f"{falhas} consultas ao DataJud falharam. Confira a coluna Consulta DataJud.", file=sys.stderr)
    if pendentes and not chave:
        print("Configure DATAJUD_API_KEY para preencher os dados do DataJud.", file=sys.stderr)
    return 1 if falhas or (pendentes and not chave) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, URLError, ValueError, KeyError, TypeError) as erro:
        sys.exit(f"Falha na consulta ou na gravação do CSV: {erro}")
