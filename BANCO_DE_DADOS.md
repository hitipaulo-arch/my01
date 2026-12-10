# 🗄️ Banco de dados do app de Produção

O app de produção (`/producao-setor/`) passou a rodar sobre **PostgreSQL**, em vez
da planilha Google. O fluxo não muda: os mesmos **13 setores**, o mesmo login por
**PIN**, o mesmo app instalável no celular (`/m/`-style PWA). O que muda é a
infraestrutura por baixo — e o que ela passa a permitir.

| | Planilha (antes) | Banco (agora) |
|---|---|---|
| Gravação | linha a linha, sem transação | **transação**: setor + histórico + conclusão da OP, tudo ou nada |
| Setor repetido na mesma OP | passava em silêncio | **impedido** por chave única |
| Número da OP | `MAX` da aba (colide em uso simultâneo) | **contador atômico** no banco |
| Excluir OP | apaga linhas espalhadas | **cascata** por chave estrangeira |
| Relatórios | não dava para agregar | tempo médio por etapa, prazos, CSV |

---

## 1. Configurar

### Desenvolvimento (PostgreSQL embarcado, sem instalar nada)

Quando não há PostgreSQL na máquina (nem Docker, nem permissão de apt), o
script abaixo sobe um **PostgreSQL 16 real** a partir do pacote `pgserver`,
com os dados em `instance/pgdata` — fora do Git e persistentes entre reinícios:

```bash
pip install -r requirements.txt pgserver

python scripts/dev_postgres.py start   # sobe o servidor e cria o banco "producao"
python scripts/dev_postgres.py url     # imprime a URL de conexão

export PRODUCAO_SECRET_KEY=$(python -c 'import secrets; print(secrets.token_hex(32))')
export PRODUCAO_STORAGE=banco
export PRODUCAO_DATABASE_URL="$(python scripts/dev_postgres.py url)"
export PRODUCAO_ADMIN_PIN=123456

python scripts/init_db_producao.py     # cria as tabelas (idempotente)
python producao_app.py                 # http://localhost:5001
```

Comandos úteis: `psql` (abre o prompt), `psql --comando "select …"`,
`stop`, e `start --reset` (apaga o cluster e recomeça vazio).

> `pgserver` é **só para desenvolvimento**. Em produção use o PostgreSQL da
> hospedagem (Railway, Render, Supabase, Neon…) — o app não precisa do pacote.

### Desenvolvimento rápido (SQLite, sem servidor)

```bash
export PRODUCAO_STORAGE=banco
export PRODUCAO_DATABASE_URL=sqlite:///instance/producao.db
python scripts/init_db_producao.py
```

SQLite serve para desenvolver, mas **não** é o banco de produção: a validação de
concorrência (contador de IDs, chave única sob carga) só vale de verdade no
PostgreSQL.

### Produção (PostgreSQL)

```bash
# 1. banco criado (Docker local, Railway, Render, Supabase, Neon…)
# 2. variáveis do app
PRODUCAO_STORAGE=banco
PRODUCAO_DATABASE_URL=postgresql://usuario:senha@host:5432/producao
PRODUCAO_SECRET_KEY=<chave gerada com secrets.token_hex(32)>
PRODUCAO_ADMIN_PIN=<PIN inicial da gestão>

# 3. esquema
python scripts/init_db_producao.py

# 4. subir
gunicorn -w 2 --threads 4 -b 0.0.0.0:5001 producao_app:app
```

> **Hospedagem:** se a plataforma já define `DATABASE_URL` (Railway, Render,
> Heroku), ela é usada automaticamente quando `PRODUCAO_DATABASE_URL` está vazio.
> O formato `postgres://…` entregue por essas plataformas é convertido para o
> driver `psycopg` sem intervenção.

### Modos disponíveis (`PRODUCAO_STORAGE`)

| Valor | Onde grava | Para quê |
|---|---|---|
| `banco` (padrão novo) | PostgreSQL / SQLite | produção, relatórios |
| `local` | arquivo JSON em `instance/` | testes rápidos, sem dependência |
| `sheets` | planilha Google | modo original (compatibilidade) |

O sistema de OS (`/`, `/m/`) **não foi alterado** e continua na planilha.

---

## 2. Migrar a planilha existente

A migração copia OPs, status de cada setor, histórico e PINs. Ela é
**idempotente** — rodar de novo não duplica nada — e **não inventa dado**: OP ou
setor que não existir na planilha não aparece no banco.

```bash
# ensaio primeiro: mostra quanto seria copiado, sem gravar
PRODUCAO_DATABASE_URL=postgresql://... \
PRODUCAO_SPREADSHEET_ID=<id da planilha> \
python scripts/init_db_producao.py --migrar-planilha --dry-run

# valendo
PRODUCAO_DATABASE_URL=postgresql://... \
PRODUCAO_SPREADSHEET_ID=<id da planilha> \
python scripts/init_db_producao.py --migrar-planilha
```

O contador de IDs é sincronizado com o maior número migrado: se a planilha
terminou em `OP-0142`, a próxima OP criada no banco é a `OP-0143`.

Depois de validar, troque `PRODUCAO_STORAGE=sheets` por `PRODUCAO_STORAGE=banco`.
A planilha pode continuar existindo, intocada, como arquivo morto.

---

## 3. O esquema

```
ops            1 linha por ordem de produção
op_setores     1 linha por OP por setor (único: op_id + setor)
historico      cada mudança de status, com quem alterou
acessos        PIN (hash) da gestão e de cada setor
contadores     sequência atômica dos IDs (OP-0001…)
meta           versão do esquema (migrações futuras)
```

Campos de `ops`: `id`, `criado_em`, `nome_item`, `codigo`, `mtc`, `quantidade`,
`cliente`, `prazo`, `material`, `observacao`, `criado_por`, `concluida_em`.

Campos de `op_setores`: `op_id`, `setor`, `status`, `iniciado_em`, `concluido_em`,
`atualizado_em`, `atualizado_por`, `observacao`.

As datas ficam em `TIMESTAMP`/`DATE` **sem fuso**, no horário local da fábrica.
A conversão para `dd/mm/aaaa` acontece na borda (`storage_db.py`), então as
telas continuam iguais.

Para inspecionar direto:

```sql
-- OPs em aberto com prazo vencido
SELECT id, nome_item, prazo FROM ops
WHERE concluida_em IS NULL AND prazo < CURRENT_DATE
ORDER BY prazo;

-- Onde a produção está parada
SELECT setor, status, COUNT(*)
FROM op_setores
GROUP BY setor, status
ORDER BY setor;

-- Tempo médio (horas) de cada etapa nos últimos 30 dias
SELECT setor,
       COUNT(*) AS concluidas,
       ROUND(AVG(EXTRACT(EPOCH FROM (concluido_em - iniciado_em)) / 3600)::numeric, 1) AS media_horas
FROM op_setores
WHERE status = 'Concluído'
  AND concluido_em >= NOW() - INTERVAL '30 days'
GROUP BY setor
ORDER BY media_horas DESC;
```

---

## 4. O que a tela nova mostra

`/producao-setor/relatorios` (só gestão, com o PIN da gestão):

* OPs no total, em aberto, com prazo vencido;
* quantas foram concluídas no período (7 / 30 / 90 dias);
* **% de entregas no prazo** (compara `concluida_em` com `prazo`);
* desempenho por setor: quantidade concluída e **tempo médio da etapa**;
* lista das concluídas no período, com link para cada OP;
* **⬇️ Baixar CSV** de todas as OPs (`/relatorios/ops.csv`, `;` como separador e
  BOM UTF-8 — abre direto no Excel em português).

---

## 5. Backup

```bash
# dump completo (diário, via cron)
pg_dump --no-owner --format=custom "$PRODUCAO_DATABASE_URL" \
        > /backup/producao-$(date +%F).dump

# restaurar
pg_restore --clean --no-owner -d "$PRODUCAO_DATABASE_URL" /backup/producao-2026-12-08.dump
```

No SQLite é só copiar o arquivo (`instance/producao.db`) com o app parado.

---

## 6. Testes

```bash
# SQLite (padrão, rápido)
python -m pytest tests/test_producao_db.py -v

# Mesmo SQL, agora no PostgreSQL de verdade
python scripts/dev_postgres.py start
PRODUCAO_TESTE_DATABASE_URL="$(python scripts/dev_postgres.py url)" \
    python -m pytest tests/test_producao_db.py -v
```

41 testes cobrem esquema idempotente, unicidade por setor, IDs únicos sob
concorrência, histórico, conclusão automática da OP, cascata de exclusão, PINs,
agregações, migração (inclusive `--dry-run`) e as telas de relatório/CSV. A
suíte inteira (285 testes) passa nos dois bancos.

> O banco de teste indicado em `PRODUCAO_TESTE_DATABASE_URL` é **recriado** no
> início da suíte — nunca aponte para o banco de produção.
