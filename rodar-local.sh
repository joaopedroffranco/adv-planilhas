#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
set -a
source ./.env
set +a

if [[ "${1:-}" == "--testar-djen" ]]; then
    exec python3 consultar_djen.py "$@"
fi

if [[ -z "${GOOGLE_APPLICATION_CREDENTIALS:-}" ]]; then
    chave_local="$HOME/.config/adv-planilhas/google-sheets.json"
    if [[ -r "$chave_local" ]]; then
        export GOOGLE_APPLICATION_CREDENTIALS="$chave_local"
    elif [[ ! -r "${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/application_default_credentials.json" ]]; then
        printf 'Credencial Google ausente. Configure o login local sem chave conforme o README ou indique uma credencial autorizada em GOOGLE_APPLICATION_CREDENTIALS.\n' >&2
        exit 1
    fi
elif [[ ! -r "$GOOGLE_APPLICATION_CREDENTIALS" ]]; then
    printf 'O arquivo em GOOGLE_APPLICATION_CREDENTIALS não pode ser lido.\n' >&2
    exit 1
fi

printf 'Testando o acesso ao DJEN...\n'
python3 consultar_djen.py --testar-djen "$@"

if [[ ! -x .venv/bin/python ]]; then
    python3 -m venv .venv
fi
if ! cmp -s requirements.txt .venv/requirements-instalados.txt; then
    .venv/bin/python -m pip install -r requirements.txt
    cp requirements.txt .venv/requirements-instalados.txt
fi

if ! command -v ollama >/dev/null 2>&1; then
    printf 'Instale o Ollama para continuar: https://ollama.com/download/mac\n' >&2
    exit 1
fi

export OLLAMA_HOST=127.0.0.1:11434
export OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3:4b-instruct}"
ollama_pronto() {
    curl -fsS --max-time 2 "http://$OLLAMA_HOST/api/tags" >/dev/null 2>&1
}

if ! ollama_pronto; then
    printf 'Iniciando o Ollama local...\n'
    ollama serve >.venv/ollama.log 2>&1 &
    ollama_pid=$!
    trap 'kill "$ollama_pid" 2>/dev/null || true; wait "$ollama_pid" 2>/dev/null || true' EXIT
    for tentativa in {1..30}; do
        if ollama_pronto; then
            break
        fi
        if ! kill -0 "$ollama_pid" 2>/dev/null; then
            break
        fi
        sleep 1
    done
    if ! ollama_pronto; then
        printf 'O Ollama não iniciou. Confira .venv/ollama.log.\n' >&2
        exit 1
    fi
fi

if ! ollama show "$OLLAMA_MODEL" >/dev/null 2>&1; then
    ollama pull "$OLLAMA_MODEL"
fi

printf 'Sincronizando com o Google Sheets...\n'
.venv/bin/python sincronizar_sheets.py "$@"
