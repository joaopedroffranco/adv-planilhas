#!/usr/bin/env python3
import csv
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from consultar_djen import (
    COLUNAS_PROCESSOS,
    COLUNAS_PUBLICACOES,
    COLUNAS_REVISAO,
    interpretar_ollama,
)

PUBLICACOES = "Publicações"
PROCESSOS = "Processos"
EXECUCOES = "Execuções"
CABECALHOS = {
    PUBLICACOES: COLUNAS_PUBLICACOES + COLUNAS_REVISAO,
    PROCESSOS: COLUNAS_PROCESSOS,
    EXECUCOES: [
        "Data UTC", "Publicações novas", "Interpretações concluídas",
        "Interpretações pendentes", "Processos no lote", "Falhas DataJud", "Resultado",
    ],
}
STATUS_OLLAMA = "Sugestão do Ollama: confirmar com o Tales"
SEM_PROVIDENCIA = "Ollama não identificou providência; conferir o teor"
SEM_TEOR = "Sem teor disponível"


FORMATO_DATA = {"type": "DATE", "pattern": "dd/mm/yyyy"}
FORMATO_DATA_UTC = {"type": "DATE_TIME", "pattern": 'dd/mm/yyyy hh:mm:ss "UTC"'}
COLUNAS_DATAS = {
    PUBLICACOES: {"B": FORMATO_DATA, "P": FORMATO_DATA},
    PROCESSOS: {"F": FORMATO_DATA_UTC},
    EXECUCOES: {"A": FORMATO_DATA_UTC},
}
EPOCA_SHEETS = datetime(1899, 12, 30, tzinfo=timezone.utc)


def data_para_sheets(valor):
    if not isinstance(valor, str) or not valor:
        return valor
    try:
        data = datetime.fromisoformat(valor.replace("Z", "+00:00"))
    except ValueError:
        return valor
    if data.tzinfo is None:
        data = data.replace(tzinfo=timezone.utc)
    return (data - EPOCA_SHEETS).total_seconds() / 86400


def formatar_datas(sheet_id, aba):
    for letra, formato in COLUNAS_DATAS[aba].items():
        indice = ord(letra) - ord("A")
        yield {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 1,
                      "startColumnIndex": indice, "endColumnIndex": indice + 1},
            "cell": {"userEnteredFormat": {"numberFormat": formato}},
            "fields": "userEnteredFormat.numberFormat",
        }}


class Sheets:
    def __init__(self, sessao, planilha):
        self.sessao = sessao
        self.url = f"https://sheets.googleapis.com/v4/spreadsheets/{quote(planilha, safe='')}"

    def chamar(self, metodo, caminho="", **kwargs):
        resposta = self.sessao.request(metodo, self.url + caminho, timeout=60, **kwargs)
        if not resposta.ok:
            raise RuntimeError(f"Google Sheets retornou HTTP {resposta.status_code} ({metodo}).")
        return resposta.json()

    def ler(self, aba, intervalo):
        faixa = quote(f"'{aba}'!{intervalo}", safe="")
        return self.chamar(
            "GET", f"/values/{faixa}", params={"valueRenderOption": "UNFORMATTED_VALUE"}
        ).get("values", [])

    def atualizar(self, alteracoes):
        if alteracoes:
            self.chamar("POST", "/values:batchUpdate", json={
                "valueInputOption": "RAW",
                "data": [{"range": faixa, "values": valores} for faixa, valores in alteracoes],
            })

    def anexar(self, aba, intervalo, linhas):
        if linhas:
            faixa = quote(f"'{aba}'!{intervalo}", safe="")
            self.chamar(
                "POST", f"/values/{faixa}:append",
                params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                json={"values": linhas},
            )

    def preparar(self):
        existentes = self.chamar("GET", params={"fields": "sheets(properties(title,sheetId))"})
        abas = {item["properties"]["title"]: item["properties"]["sheetId"]
                for item in existentes.get("sheets", [])}
        novas = [{"addSheet": {"properties": {"title": aba, "gridProperties": {
            "frozenRowCount": 1,
        }}}} for aba in CABECALHOS if aba not in abas]
        if novas:
            resposta = self.chamar("POST", ":batchUpdate", json={"requests": novas})
            for item in resposta["replies"]:
                propriedades = item["addSheet"]["properties"]
                abas[propriedades["title"]] = propriedades["sheetId"]

        cabecalhos = []
        formatacao = []
        for aba, colunas in CABECALHOS.items():
            existentes = self.ler(aba, "1:1")
            if not existentes:
                if self.ler(aba, "A2:A"):
                    raise ValueError(f"A aba {aba} tem registros sem cabeçalho.")
                cabecalhos.append((f"'{aba}'!A1", [colunas]))
                formatacao.extend(formatar_datas(abas[aba], aba))
            elif existentes[0][:len(colunas)] != colunas:
                raise ValueError(f"Cabeçalho incompatível na aba {aba}.")
        if formatacao:
            self.chamar("POST", ":batchUpdate", json={"requests": formatacao})
        self.atualizar(cabecalhos)


def ler_csv(arquivo):
    with arquivo.open(newline="", encoding="utf-8-sig") as origem:
        return list(csv.DictReader(origem))


def chave_processo(tribunal, numero):
    return str(tribunal).upper().strip(), re.sub(r"[^0-9]", "", str(numero))


def sincronizar_publicacoes(sheets, publicacoes, modelo):
    ids = {str(linha[0]): indice for indice, linha in enumerate(
        sheets.ler(PUBLICACOES, "A2:A"), 2
    ) if linha and linha[0] != ""}
    novas = {
        linha["ID"]: linha for linha in publicacoes if linha["ID"] not in ids
    }

    # Grave o teor e a extração determinística antes de executar o modelo.
    colunas = COLUNAS_PUBLICACOES + COLUNAS_REVISAO[:-1]
    sheets.anexar(PUBLICACOES, "A:O", [
        [data_para_sheets(linha[coluna]) if coluna == "Data de disponibilização" else linha[coluna]
         for coluna in colunas] for linha in novas.values()
    ])

    status = sheets.ler(PUBLICACOES, "O2:O")
    ids = sheets.ler(PUBLICACOES, "A2:A")
    finalizados = {STATUS_OLLAMA, SEM_PROVIDENCIA, SEM_TEOR}
    pendentes = [
        indice for indice, linha in enumerate(ids, 2)
        if linha and linha[0] != ""
        and (indice - 2 >= len(status) or not status[indice - 2]
             or status[indice - 2][0] not in finalizados)
    ]

    concluidas = 0
    # Limita o trabalho por rodada, priorizando as linhas mais antigas.
    for indice in pendentes[:5]:
        linha = sheets.ler(PUBLICACOES, f"G{indice}")
        teor = linha[0][0] if linha and linha[0] else ""
        revisao = interpretar_ollama(teor, modelo)
        sheets.atualizar([(f"'{PUBLICACOES}'!J{indice}:O{indice}", [revisao[:-1]])])
        if revisao[5] in finalizados:
            concluidas += 1
    return len(novas), concluidas, len(pendentes) - concluidas


def sincronizar_processos(sheets, processos):
    existentes = {
        chave_processo(*linha[:2]): indice
        for indice, linha in enumerate(sheets.ler(PROCESSOS, "A2:B"), 2)
        if len(linha) >= 2 and all(linha[:2])
    }
    novos = []
    alteracoes = []
    for processo in processos:
        chave = chave_processo(processo["Tribunal"], processo["Processo"])
        linha = [data_para_sheets(processo[coluna]) if coluna == "Data da última movimentação"
                 else processo[coluna] for coluna in COLUNAS_PROCESSOS]
        indice = existentes.get(chave)
        if indice is None:
            novos.append(linha)
        elif processo["Consulta DataJud"] == "OK":
            alteracoes.append((f"'{PROCESSOS}'!C{indice}:H{indice}", [linha[2:]]))
        else:
            alteracoes.append((f"'{PROCESSOS}'!G{indice}", [[processo["Consulta DataJud"]]]))

    sheets.atualizar(alteracoes)
    sheets.anexar(PROCESSOS, "A:H", novos)


def main():
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    planilha = os.environ["SPREADSHEET_ID"]
    if not os.environ.get("DATAJUD_API_KEY", "").strip():
        raise ValueError("Configure o secret DATAJUD_API_KEY.")
    credenciais, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    modelo = os.environ.get("OLLAMA_MODEL", "qwen3:4b-instruct")

    with AuthorizedSession(credenciais) as sessao, TemporaryDirectory() as pasta:
        sheets = Sheets(sessao, planilha)
        sheets.preparar()
        publicacoes = Path(pasta) / "publicacoes.csv"
        processos = Path(pasta) / "processos.csv"
        comando = [
            sys.executable, str(Path(__file__).with_name("consultar_djen.py")),
            "--saida", str(publicacoes), "--saida-processos", str(processos),
            *sys.argv[1:],
        ]
        try:
            resultado = subprocess.run(comando, stdin=subprocess.DEVNULL, timeout=720)
            if not publicacoes.is_file() or not processos.is_file():
                raise RuntimeError(f"Coleta não gerou os dois CSVs (código {resultado.returncode}).")
            registros = ler_csv(processos)
            sincronizar_processos(sheets, registros)
            novas, concluidas, pendentes = sincronizar_publicacoes(sheets, ler_csv(publicacoes), modelo)
            falhas = sum(
                linha["Consulta DataJud"].startswith("Erro no DataJud:") for linha in registros
            )
            parcial = bool(resultado.returncode or pendentes or falhas)
            sheets.anexar(EXECUCOES, "A:G", [[
                data_para_sheets(datetime.now(timezone.utc).isoformat()), novas, concluidas, pendentes,
                len(registros), falhas, "Parcial" if parcial else "OK",
            ]])
            print(f"{novas} publicações novas. Ollama: {concluidas} concluídas e {pendentes} pendentes.")
            return int(parcial)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as erro:
            sheets.anexar(EXECUCOES, "A:G", [[
                data_para_sheets(datetime.now(timezone.utc).isoformat()), "", "", "", "", "", str(erro),
            ]])
            raise


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as erro:
        sys.exit(f"Falha na sincronização: {erro}")
