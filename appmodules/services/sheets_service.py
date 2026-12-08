"""Serviço para gerenciar Google Sheets."""

import gspread
import logging
import datetime
import json
import os
import re
import time
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Optional, List, Any, Tuple
from flask import current_app
from google.oauth2.service_account import Credentials
from config import Config

logger = logging.getLogger(__name__)

# Chaves de cache (compartilháveis entre workers via Redis)
_CACHE_PREFIX = Config.CACHE.CACHE_KEY_PREFIX.strip() or "my01"
CACHE_KEY_OS = f"{_CACHE_PREFIX}:sheets:os:all"
CACHE_KEY_PRODUCAO = f"{_CACHE_PREFIX}:sheets:producao:all"


class SheetsService:
    """Gerencia conexão e operações com Google Sheets."""

    WHATSAPP_HEADER = "WhatsApp do solicitante"
    PRODUCAO_HEADERS = [
        "ID",
        "Carimbo de data/hora",
        "Nome do item",
        "Código",
        "Número do projeto MTC",
        "Quantidade produzida",
        "Meta de produção",
        "Status",
        "Observação",
        "Responsável",
        "Informações adicionais",
        "Origem",
        "Criado por",
    ]

    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive.file",
    ]

    def __init__(
        self,
        creds_file: str,
        sheet_id: str,
        sheet_tab: str,
        horario_tab: str,
        usuarios_tab: str,
        producao_tab: str,
    ):
        """Inicializa o serviço de Sheets."""
        self.sheet_id = sheet_id
        self.sheet_tab = sheet_tab
        self.horario_tab = horario_tab
        self.usuarios_tab = usuarios_tab
        self.producao_tab = producao_tab
        self.client = None
        self.sheet = None
        self.sheet_horario = None
        self.sheet_usuarios = None
        self.sheet_producao = None
        self.error = None

        self.usuarios_error = None
        # TTLs configuráveis — fonte única em Config.CACHE
        self._os_cache_ttl_seconds = Config.CACHE.OS_CACHE_TTL_SECONDS
        self._producao_cache_ttl_seconds = Config.CACHE.PRODUCAO_CACHE_TTL_SECONDS

        self._init_connection(creds_file)

    def _get_cache(self):
        """Retorna instância do Flask-Caching (Redis em prod, SimpleCache em dev)."""
        try:
            ext = current_app.extensions.get("cache")
            if ext is None:
                return None
            # Flask-Caching armazena {Cache_instance: backend} em extensions['cache']
            if isinstance(ext, dict):
                # Pega o primeiro valor (backend) que é o que tem .set/.get/.delete
                for backend in ext.values():
                    return backend
                return None
            return ext
        except RuntimeError:
            # Fallback para contexto sem app (ex.: testes isolados)
            return None

    def _retry(self, fn, *args, **kwargs):
        """Executa chamada com retries exponenciais para operações contra Google Sheets."""
        max_retries = max(1, int(os.getenv("SHEETS_MAX_RETRIES", "3")))
        delay = float(os.getenv("SHEETS_RETRY_INITIAL_DELAY", "0.5"))
        backoff = float(os.getenv("SHEETS_RETRY_BACKOFF", "2.0"))
        last_exc = None
        for attempt in range(1, max_retries + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                last_exc = e
                if attempt == max_retries:
                    logger.error(f"Sheets call failed after {attempt} attempts: {e}")
                    raise
                logger.warning(
                    f"Sheets call failed (attempt {attempt}/{max_retries}): {e}; retrying in {delay}s"
                )
                time.sleep(delay)
                delay *= backoff
        # should never reach here
        raise last_exc

    def _init_connection(self, creds_file: str) -> None:
        """Inicializa conexão com Google Sheets."""
        try:
            self._validate_credentials_file(creds_file)
            creds = Credentials.from_service_account_file(
                creds_file, scopes=self.SCOPES
            )
            logger.info("Credenciais carregadas com sucesso")

            self.client = gspread.authorize(creds)
            spreadsheet = self.client.open_by_key(self.sheet_id)

            # Conecta à aba principal
            try:
                self.sheet = spreadsheet.worksheet(self.sheet_tab)
                logger.info(f"Conectado à aba '{self.sheet_tab}'")
            except Exception:
                self.sheet = spreadsheet.add_worksheet(
                    title=self.sheet_tab, rows=2000, cols=20
                )
                self._retry(
                    self.sheet.append_row,
                    [
                        "ID",
                        "Carimbo de data/hora",
                        "Nome do solicitante",
                        "Setor",
                        "Data da Solicitação",
                        "Descrição",
                        "Equipamento/Local",
                        "Prioridade",
                        "Status da OS",
                        "Informações adicionais",
                        "Serviço realizado",
                        "Horario de Inicio",
                        "Horario de Andamento",
                        "Horario de Término",
                        "Horas trabalhadas",
                        self.WHATSAPP_HEADER,
                    ],
                )
                logger.info(f"Aba '{self.sheet_tab}' criada com cabeçalho")

            self._ensure_whatsapp_column()

            # Conecta à aba de horário
            try:
                self.sheet_horario = spreadsheet.worksheet(self.horario_tab)
                logger.info(f"Conectado à aba '{self.horario_tab}'")
            except Exception:
                self.sheet_horario = spreadsheet.add_worksheet(
                    title=self.horario_tab, rows=1000, cols=10
                )
                self._retry(
                    self.sheet_horario.append_row,
                    [
                        "Data",
                        "Funcionário",
                        "Pedido/OS",
                        "Tipo",
                        "Horário",
                        "Observação",
                    ],
                )
                logger.info(f"Aba '{self.horario_tab}' criada")

            # Conecta à aba de usuários
            try:
                self.sheet_usuarios = spreadsheet.worksheet(self.usuarios_tab)
                logger.info(f"Conectado à aba '{self.usuarios_tab}'")
            except Exception:
                try:
                    self.sheet_usuarios = spreadsheet.add_worksheet(
                        title=self.usuarios_tab, rows=1000, cols=10
                    )
                    self._retry(
                        self.sheet_usuarios.append_row,
                        ["Username", "Senha", "Role", "Data de Cadastro"],
                    )
                    logger.info(f"Aba '{self.usuarios_tab}' criada")
                except Exception as e:
                    self.sheet_usuarios = None
                    self.usuarios_error = str(e)
                    logger.warning(
                        f"Não foi possível inicializar a aba '{self.usuarios_tab}': {e}"
                    )

                # Conecta à aba de produção
                try:
                    self.sheet_producao = spreadsheet.worksheet(self.producao_tab)
                    logger.info(f"Conectado à aba '{self.producao_tab}'")
                except Exception:
                    try:
                        self.sheet_producao = spreadsheet.add_worksheet(
                            title=self.producao_tab, rows=2000, cols=20
                        )
                        self._retry(
                            self.sheet_producao.append_row, self.PRODUCAO_HEADERS
                        )
                        logger.info(f"Aba '{self.producao_tab}' criada com cabeçalho")
                    except Exception as e:
                        self.sheet_producao = None
                        logger.warning(
                            f"Não foi possível inicializar a aba '{self.producao_tab}': {e}"
                        )
                else:
                    self._ensure_producao_headers()

        except FileNotFoundError:
            logger.error("Arquivo 'credentials.json' não encontrado")
            self.error = "Credenciais não encontradas"
        except ValueError as e:
            logger.error(f"Credenciais inválidas: {e}")
            self.error = str(e)
        except Exception as e:
            logger.error(f"Erro ao conectar à planilha: {e}")
            self.error = str(e)

    def _validate_credentials_file(self, creds_file: str) -> None:
        """Valida formato mínimo do credentials.json antes de autenticar."""
        creds_path = Path(creds_file)
        if not creds_path.exists():
            raise FileNotFoundError(creds_file)

        data = json.loads(creds_path.read_text(encoding="utf-8"))
        placeholders = {
            "SUBSTITUA",
            "SUBSTITUA_COM_SEU_PROJECT_ID",
            "SUA_PRIVATE_KEY_AQUI",
            "SEU_PROJECT_ID_AQUI",
        }

        private_key = str(data.get("private_key", "")).strip()
        client_email = str(data.get("client_email", "")).strip()
        project_id = str(data.get("project_id", "")).strip()

        if (
            not private_key
            or private_key in placeholders
            or "BEGIN PRIVATE KEY" not in private_key
        ):
            raise ValueError(
                "credentials.json inválido: campo 'private_key' ausente/placeholder. "
                "Use JSON real de service account."
            )

        if not client_email or client_email in placeholders or "@" not in client_email:
            raise ValueError(
                "credentials.json inválido: campo 'client_email' ausente/placeholder."
            )

        if not project_id or project_id in placeholders:
            raise ValueError(
                "credentials.json inválido: campo 'project_id' ausente/placeholder."
            )

    def is_available(self) -> Tuple[bool, Optional[str]]:
        """Verifica se a conexão está disponível."""
        if self.sheet is None:
            return False, self.error or "Sheets não disponível"
        return True, None

    def _ensure_usuarios_sheet(self) -> bool:
        """Garante que a aba de usuários esteja disponível."""
        if self.sheet_usuarios:
            return True

        if not self.client:
            self.usuarios_error = (
                self.usuarios_error or "Cliente do Google Sheets indisponível"
            )
            return False

        try:
            spreadsheet = self.client.open_by_key(self.sheet_id)
            try:
                self.sheet_usuarios = spreadsheet.worksheet(self.usuarios_tab)
            except Exception:
                self.sheet_usuarios = spreadsheet.add_worksheet(
                    title=self.usuarios_tab, rows=1000, cols=10
                )
                self._retry(
                    self.sheet_usuarios.append_row,
                    ["Username", "Senha", "Role", "Data de Cadastro"],
                )
            self.usuarios_error = None
            # Garantir coluna extra 'Data de Cadastro' caso aba exista sem ela
            try:
                headers = self._retry(self.sheet_usuarios.row_values, 1)
                if "Data de Cadastro" not in headers:
                    self._retry(
                        self.sheet_usuarios.update_cell,
                        1,
                        len(headers) + 1,
                        "Data de Cadastro",
                    )
            except Exception:
                pass
            return True
        except Exception as e:
            self.usuarios_error = str(e)
            logger.error(f"Erro ao garantir aba de usuários '{self.usuarios_tab}': {e}")
            return False

    def _invalidate_os_cache(self) -> None:
        """Invalida cache compartilhado de OS após qualquer mutação."""
        cache = self._get_cache()
        if cache is not None:
            try:
                cache.delete(CACHE_KEY_OS)
                return
            except Exception as e:
                logger.warning(f"Falha ao invalidar cache OS no Redis: {e}")

    def _invalidate_producao_cache(self) -> None:
        """Invalida cache compartilhado de produção após qualquer mutação."""
        cache = self._get_cache()
        if cache is not None:
            try:
                cache.delete(CACHE_KEY_PRODUCAO)
                return
            except Exception as e:
                logger.warning(f"Falha ao invalidar cache produção no Redis: {e}")

    @staticmethod
    def _normalize_headers(headers: List[Any]) -> List[str]:
        """Normaliza cabeçalhos da planilha mantendo compatibilidade com legado."""
        normalized_headers = []
        for idx, header in enumerate(headers):
            header_text = str(header or "").strip()
            if idx == 0 and header_text in ("", "/"):
                header_text = "ID"
            normalized_headers.append(header_text)
        return normalized_headers

    @staticmethod
    def _normalize_header_name(value: Any) -> str:
        """Normaliza um cabeçalho para comparação sem diferenciar maiúsculas."""
        return re.sub(r"\s+", " ", str(value or "").strip()).casefold()

    def _align_os_row_to_headers(self, row_data: list) -> list:
        """Monta a linha da OS conforme a ordem atual dos cabeçalhos."""
        headers = self._normalize_headers(
            self._retry(self.sheet.row_values, 1)
        )
        canonical_headers = [
            "ID",
            "Carimbo de data/hora",
            "Nome do solicitante",
            "Setor",
            "Data da Solicitação",
            "Descrição",
            "Equipamento/Local",
            "Prioridade",
            "Status da OS",
            "Informações adicionais",
            "Serviço realizado",
            "Horario de Inicio",
            "Horario de Andamento",
            "Horario de Término",
            "Horas trabalhadas",
            self.WHATSAPP_HEADER,
        ]
        values_by_header = dict(zip(canonical_headers, row_data))
        aliases = {
            "Setor em que será realizado o serviço": "Setor",
            "Descrição do Problema ou Serviço Solicitado": "Descrição",
            "Equipamento ou Local afetado": "Equipamento/Local",
            "Nível de prioridade": "Prioridade",
            "WhatsApp": self.WHATSAPP_HEADER,
            "Whatsapp do solicitante": self.WHATSAPP_HEADER,
            "Whatsapp": self.WHATSAPP_HEADER,
        }

        values_by_normalized_header = {
            self._normalize_header_name(header): value
            for header, value in values_by_header.items()
        }
        for alias, canonical in aliases.items():
            values_by_normalized_header[self._normalize_header_name(alias)] = (
                values_by_normalized_header[
                    self._normalize_header_name(canonical)
                ]
            )

        return [
            values_by_normalized_header.get(
                self._normalize_header_name(header), ""
            )
            for header in headers
        ]

    @staticmethod
    def _normalize_os_id(value: Any) -> str:
        """Normaliza IDs da OS vindos do formulário ou da planilha.

        Evita variações como espaços, apóstrofo inicial do Sheets, números com
        sufixo `.0` e notação científica em valores numéricos grandes.
        """
        texto = str(value or "").strip()
        if not texto:
            return ""

        if texto.startswith("'"):
            texto = texto[1:].strip()

        candidato = texto.replace(",", ".")
        try:
            numero = Decimal(candidato)
        except (InvalidOperation, ValueError):
            return texto

        if numero == numero.to_integral_value():
            return str(int(numero))

        normalizado = format(numero.normalize(), "f").rstrip("0").rstrip(".")
        return normalizado or texto

    def _build_os_list_from_values(self, data: List[List[str]]) -> List[dict]:
        """Converte matriz da planilha em lista de dicionários de OS."""
        if len(data) < 2:
            return []

        normalized_headers = self._normalize_headers(data[0])
        os_list = []

        for i, row in enumerate(data[1:], start=2):
            if not any(row):
                continue

            full_row = row + [""] * (len(normalized_headers) - len(row))
            os_dict = dict(zip(normalized_headers, full_row))
            os_dict["row_id"] = i

            if str(os_dict.get("Status da OS", "")).strip().lower() not in (
                "cancelada",
                "cancelado",
            ):
                os_list.append(os_dict)

        return os_list

    def get_next_id(self) -> Any:
        """Obtém o próximo ID disponível.

        Por padrão retorna um UUID4 string para evitar race conditions em escrita concorrente.
        Mantém fallback para comportamento numérico legado caso UUID não esteja disponível.
        """
        try:
            if not self.sheet:
                return str(datetime.datetime.now().timestamp())

            ids_column = self._retry(self.sheet.col_values, 1)
            if ids_column:
                ids_column = ids_column[1:]  # Remove cabeçalho

            # Preferir UUID para novos registros
            try:
                import uuid

                return str(uuid.uuid4())
            except Exception:
                ids_numericos = []
                for id_val in ids_column or []:
                    try:
                        if id_val and str(id_val).strip():
                            ids_numericos.append(int(self._normalize_os_id(id_val)))
                    except ValueError:
                        continue
                return max(ids_numericos) + 1 if ids_numericos else 1
        except Exception as e:
            logger.error(f"Erro ao obter próximo ID: {e}")
            return str(int(datetime.datetime.now().timestamp()))

    def _ensure_whatsapp_column(self) -> None:
        """Garante a existência da coluna de WhatsApp do solicitante no cabeçalho."""
        try:
            if not self.sheet:
                return

            headers = self._retry(self.sheet.row_values, 1)
            if self.WHATSAPP_HEADER in headers:
                return

            next_col = len(headers) + 1
            self._retry(self.sheet.update_cell, 1, next_col, self.WHATSAPP_HEADER)
            logger.info(
                "Coluna '%s' adicionada na aba '%s'",
                self.WHATSAPP_HEADER,
                self.sheet_tab,
            )
        except Exception as e:
            logger.warning(
                "Falha ao garantir coluna de WhatsApp na aba '%s': %s",
                self.sheet_tab,
                e,
            )

    def add_os(self, row_data: list) -> bool:
        """Adiciona uma nova OS à planilha."""
        try:
            if not self.sheet:
                return False

            row_data = self._align_os_row_to_headers(row_data)
            next_row = len(self._retry(self.sheet.get_all_values)) + 1
            ultima_coluna = self._col_letter(len(row_data))
            self._retry(
                self.sheet.update,
                f"A{next_row}:{ultima_coluna}{next_row}",
                [row_data],
                value_input_option="RAW",
            )
            self._invalidate_os_cache()
            logger.info(
                "Nova OS adicionada na linha %s (ID: %s)",
                next_row,
                row_data[0],
            )
            return True
        except Exception as e:
            logger.error(f"Erro ao adicionar OS: {e}")
            return False

    def _ensure_producao_sheet(self) -> bool:
        """Garante que a aba de produção esteja disponível."""
        if self.sheet_producao:
            self._ensure_producao_headers()
            return True

        if not self.client:
            return False

        try:
            spreadsheet = self.client.open_by_key(self.sheet_id)
            try:
                self.sheet_producao = spreadsheet.worksheet(self.producao_tab)
                self._ensure_producao_headers()
            except Exception:
                self.sheet_producao = spreadsheet.add_worksheet(
                    title=self.producao_tab, rows=2000, cols=20
                )
                self._retry(self.sheet_producao.append_row, self.PRODUCAO_HEADERS)
            return True
        except Exception as e:
            logger.error(f"Erro ao garantir aba de produção '{self.producao_tab}': {e}")
            return False

    def _ensure_producao_headers(self) -> None:
        """Garante que a aba de produção tenha todos os cabeçalhos necessários."""
        try:
            if not self.sheet_producao:
                return

            headers = self._retry(self.sheet_producao.row_values, 1)
            for header in self.PRODUCAO_HEADERS:
                if header not in headers:
                    self._retry(
                        self.sheet_producao.update_cell, 1, len(headers) + 1, header
                    )
                    headers.append(header)
        except Exception as e:
            logger.warning(f"Não foi possível garantir cabeçalhos de produção: {e}")

    @staticmethod
    def _normalize_producao_headers(headers: List[Any]) -> List[str]:
        """Normaliza cabeçalhos da aba de produção."""
        normalized = []
        for idx, header in enumerate(headers):
            header_text = str(header or "").strip()
            if idx == 0 and header_text in ("", "/"):
                header_text = "ID"
            normalized.append(header_text)
        return normalized

    def _col_letter(self, idx: int) -> str:
        """Converte índice de coluna 1-based para letra(s) de coluna (ex.: 1->A, 27->AA)."""
        if idx <= 0:
            return ""
        result = ""
        while idx > 0:
            idx, rem = divmod(idx - 1, 26)
            result = chr(65 + rem) + result
        return result

    def _build_producao_list_from_values(self, data: List[List[str]]) -> List[dict]:
        """Converte matriz da planilha em lista de itens de produção."""
        if len(data) < 2:
            return []

        normalized_headers = self._normalize_producao_headers(data[0])
        itens = []

        for i, row in enumerate(data[1:], start=2):
            if not any(row):
                continue

            full_row = row + [""] * (len(normalized_headers) - len(row))
            item = dict(zip(normalized_headers, full_row))
            item["row_id"] = i
            itens.append(item)

        return itens

    def _align_producao_row(self, row_data: list) -> list:
        """Completa a linha até a quantidade de colunas do cabeçalho.

        ``append_row`` grava exatamente os campos recebidos: quem monta 12
        campos numa aba com 13 colunas deixa a última (``Criado por``) vazia —
        era assim que a filtragem por criador do /producao nunca funcionava.
        """

        total = len(self.PRODUCAO_HEADERS)
        linha = ["" if valor is None else valor for valor in list(row_data)]
        return linha + [""] * (total - len(linha))

    def add_producao(self, row_data: list) -> bool:
        """Adiciona um novo item de produção."""
        try:
            if not self._ensure_producao_sheet():
                return False

            row_data = self._align_producao_row(row_data)
            self._retry(
                self.sheet_producao.append_row,
                row_data,
                value_input_option="USER_ENTERED",
                insert_data_option="INSERT_ROWS",
            )
            self._invalidate_producao_cache()
            logger.info(f"Novo item de produção adicionado (ID: {row_data[0]})")
            return True
        except Exception as e:
            logger.error(f"Erro ao adicionar item de produção: {e}")
            return False

    def get_all_producao(
        self, use_cache: bool = True, force_refresh: bool = False
    ) -> List[dict]:
        """Obtém todos os itens de produção."""
        try:
            if not self._ensure_producao_sheet():
                return []

            cache = self._get_cache()
            if (
                use_cache
                and not force_refresh
                and cache is not None
            ):
                cached = cache.get(CACHE_KEY_PRODUCAO)
                if cached is not None:
                    return cached

            data = self._retry(self.sheet_producao.get_all_values)
            producao_list = self._build_producao_list_from_values(data)

            if cache is not None:
                try:
                    cache.set(
                        CACHE_KEY_PRODUCAO,
                        producao_list,
                        timeout=self._producao_cache_ttl_seconds,
                    )
                except Exception as e:
                    logger.warning(f"Falha ao gravar cache produção: {e}")

            return producao_list
        except Exception as e:
            logger.error(f"Erro ao obter produção: {e}")
            return []

    def get_producao_by_row_id(self, row_id: int) -> Optional[dict]:
        """Obtém um item de produção específico pela linha da planilha."""
        try:
            if not self._ensure_producao_sheet() or row_id < 2:
                return None

            headers = self._normalize_producao_headers(
                self._retry(self.sheet_producao.row_values, 1)
            )
            row_data = self._retry(self.sheet_producao.row_values, row_id)
            if not row_data or not any(str(v).strip() for v in row_data):
                return None

            full_row = row_data + [""] * (len(headers) - len(row_data))
            item = dict(zip(headers, full_row))
            item["row_id"] = row_id
            return item
        except Exception as e:
            logger.error(f"Erro ao obter item de produção por row_id: {e}")
            return None

    def update_producao(self, row_id: int, row_data: list) -> bool:
        """Atualiza um item de produção."""
        try:
            if not self._ensure_producao_sheet():
                return False

            ultima_coluna = self._col_letter(len(row_data))
            self._retry(
                self.sheet_producao.update,
                f"A{row_id}:{ultima_coluna}{row_id}",
                [row_data],
            )
            self._invalidate_producao_cache()
            logger.info(f"Item de produção (linha {row_id}) atualizado")
            return True
        except Exception as e:
            logger.error(f"Erro ao atualizar item de produção: {e}")
            return False

    def delete_producao(self, row_id: int) -> bool:
        """Deleta um item de produção pela linha da planilha."""
        try:
            if not self._ensure_producao_sheet() or row_id < 2:
                return False

            # Confirma que a linha existe e não está vazia
            row_data = self._retry(self.sheet_producao.row_values, row_id)
            if not row_data or not any(str(v).strip() for v in row_data):
                logger.warning(
                    f"Tentativa de deletar linha vazia (row_id={row_id})"
                )
                return False

            self._retry(self.sheet_producao.delete_rows, row_id)
            self._invalidate_producao_cache()
            logger.info(f"Item de produção (linha {row_id}) deletado")
            return True
        except Exception as e:
            logger.error(f"Erro ao deletar item de produção: {e}")
            return False

    def marcar_origem_padrao_producao(self, origem_padrao: str = "produção") -> int:
        """Marca registros antigos sem origem explícita com uma origem padrão.

        Retorna a quantidade de linhas atualizadas.
        """
        try:
            if not self._ensure_producao_sheet():
                return 0

            headers = self._retry(self.sheet_producao.row_values, 1)
            if "Origem" not in headers:
                self._retry(
                    self.sheet_producao.update_cell, 1, len(headers) + 1, "Origem"
                )
                headers = self._retry(self.sheet_producao.row_values, 1)

            origem_col = headers.index("Origem") + 1
            rows = self._retry(self.sheet_producao.get_all_values)
            total_atualizadas = 0

            for row_num, row in enumerate(rows[1:], start=2):
                origem_atual = ""
                if len(row) >= origem_col:
                    origem_atual = str(row[origem_col - 1] or "").strip()

                if origem_atual:
                    continue

                self._retry(
                    self.sheet_producao.update_cell, row_num, origem_col, origem_padrao
                )
                total_atualizadas += 1

            self._invalidate_producao_cache()
            logger.info(
                "Migração de origem concluída: %s linhas atualizadas", total_atualizadas
            )
            return total_atualizadas
        except Exception as e:
            logger.error(f"Erro ao marcar origem padrão em produção: {e}")
            return 0

    def get_all_os(
        self, use_cache: bool = True, force_refresh: bool = False
    ) -> List[dict]:
        """Obtém todas as OS (exceto canceladas)."""
        try:
            if not self.sheet:
                return []

            cache = self._get_cache()
            if (
                use_cache
                and not force_refresh
                and cache is not None
            ):
                cached = cache.get(CACHE_KEY_OS)
                if cached is not None:
                    return cached

            data = self._retry(self.sheet.get_all_values)
            os_list = self._build_os_list_from_values(data)

            if cache is not None:
                try:
                    cache.set(
                        CACHE_KEY_OS,
                        os_list,
                        timeout=self._os_cache_ttl_seconds,
                    )
                except Exception as e:
                    logger.warning(f"Falha ao gravar cache OS: {e}")

            return os_list
        except Exception as e:
            logger.error(f"Erro ao obter OS: {e}")
            return []

    def update_os(self, row_id: int, row_data: list) -> bool:
        """Atualiza uma OS."""
        try:
            if not self.sheet:
                return False

            row_data = self._align_os_row_to_headers(row_data)
            # Define a faixa dinamicamente com base na quantidade de colunas.
            ultima_coluna = self._col_letter(len(row_data))
            self._retry(
                self.sheet.update,
                f"A{row_id}:{ultima_coluna}{row_id}",
                [row_data],
                value_input_option="RAW",
            )
            self._invalidate_os_cache()
            logger.info(f"OS (linha {row_id}) atualizada")
            return True
        except Exception as e:
            logger.error(f"Erro ao atualizar OS: {e}")
            return False

    def get_os_by_row_id(self, row_id: int) -> Optional[dict]:
        """Obtém uma OS específica pelo número da linha na planilha."""
        try:
            if not self.sheet or row_id < 2:
                return None

            headers = self._normalize_headers(self._retry(self.sheet.row_values, 1))
            row_data = self._retry(self.sheet.row_values, row_id)
            if not row_data or not any(str(v).strip() for v in row_data):
                return None

            full_row = row_data + [""] * (len(headers) - len(row_data))
            os_dict = dict(zip(headers, full_row))
            os_dict["row_id"] = row_id
            return os_dict
        except Exception as e:
            logger.error(f"Erro ao obter OS por row_id: {e}")
            return None

    def get_os_by_id(self, os_id: str) -> Optional[dict]:
        """Obtém uma OS específica pelo ID."""
        try:
            if not self.sheet:
                return None

            os_id_normalizado = self._normalize_os_id(os_id)

            for os_item in self.get_all_os(use_cache=True):
                if self._normalize_os_id(os_item.get("ID", "")) == os_id_normalizado:
                    return {
                        "id": os_item.get("ID", ""),
                        "timestamp": os_item.get("Carimbo de data/hora", ""),
                        "status": os_item.get("Status da OS", ""),
                        "descricao": os_item.get("Descrição", "")
                        or os_item.get(
                            "Descrição do Problema ou Serviço Solicitado", ""
                        ),
                    }

            cell = self._retry(self.sheet.find, os_id_normalizado, in_column=1)
            if cell:
                row_data = self._retry(self.sheet.row_values, cell.row)
                return {
                    "id": row_data[0] if len(row_data) > 0 else "",
                    "timestamp": row_data[1] if len(row_data) > 1 else "",
                    "status": row_data[8] if len(row_data) > 8 else "",
                    "descricao": row_data[5] if len(row_data) > 5 else "",
                }
            return None
        except Exception as e:
            logger.error(f"Erro ao obter OS: {e}")
            return None

    def add_time_record(
        self,
        data: str,
        funcionario: str,
        pedido_os: str,
        tipo: str,
        horario: str,
        observacao: str = "",
    ) -> bool:
        """Adiciona registro de controle de horário."""
        try:
            if not self.sheet_horario:
                return False

            self._retry(
                self.sheet_horario.append_row,
                [data, funcionario, pedido_os, tipo, horario, observacao],
            )
            logger.info(f"Registro de {tipo} adicionado para {funcionario}")
            return True
        except Exception as e:
            logger.error(f"Erro ao adicionar registro de horário: {e}")
            return False

    def get_time_records(self) -> List[dict]:
        """Obtém todos os registros de controle de horário."""
        try:
            if not self.sheet_horario:
                return []

            data = self._retry(self.sheet_horario.get_all_values)
            if len(data) < 2:
                return []

            headers = data[0]
            records = []

            for row in data[1:]:
                if not any(row):
                    continue

                full_row = row + [""] * (len(headers) - len(row))
                records.append(dict(zip(headers, full_row)))

            return records
        except Exception as e:
            logger.error(f"Erro ao obter registros de horário: {e}")
            return []

    def get_usuarios_raw(self) -> List[dict]:
        """Obtém todos os usuários do Sheets."""
        try:
            if not self._ensure_usuarios_sheet():
                return []

            records = self._retry(self.sheet_usuarios.get_all_records)
            return records
        except Exception as e:
            logger.error(f"Erro ao obter usuários: {e}")
            return []

    def update_usuario(self, row_id: int, username: str, senha: str, role: str) -> bool:
        """Atualiza um usuário."""
        try:
            if not self._ensure_usuarios_sheet():
                return False
            # Atualiza Username, Senha, Role e preserva/insere Data de Cadastro como vazia
            self._retry(
                self.sheet_usuarios.update,
                f"A{row_id}:D{row_id}",
                [[username, senha, role, ""]],
            )
            logger.info(f"Usuário {username} atualizado")
            return True
        except Exception as e:
            logger.error(f"Erro ao atualizar usuário: {e}")
            return False

    def add_usuario(self, username: str, senha: str, role: str) -> bool:
        """Adiciona novo usuário."""
        try:
            if not self._ensure_usuarios_sheet():
                return False
            ts = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
            self._retry(self.sheet_usuarios.append_row, [username, senha, role, ts])
            logger.info(f"Novo usuário {username} adicionado")
            return True
        except Exception as e:
            self.usuarios_error = str(e)
            logger.error(f"Erro ao adicionar usuário: {e}", exc_info=True)
            return False

    def delete_usuario(self, username: str) -> bool:
        """Deleta um usuário."""
        try:
            if not self._ensure_usuarios_sheet():
                return False

            records = self.sheet_usuarios.get_all_records()
            for i, rec in enumerate(records, start=2):
                if str(rec.get("Username", "")).strip() == username:
                    self._retry(self.sheet_usuarios.delete_rows, i)
                    logger.info(f"Usuário {username} deletado")
                    return True

            return False
        except Exception as e:
            logger.error(f"Erro ao deletar usuário: {e}")
            return False
