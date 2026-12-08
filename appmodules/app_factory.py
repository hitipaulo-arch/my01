"""Application factory do sistema de OS.

Este módulo existe **separado** de ``appmodules/__init__.py`` de propósito: o
pacote ``appmodules`` é importado também pelo app de produção independente
(``appmodules.producao_web``), que não deve arrastar as dependências do sistema
de OS — em especial ``config.py``, que exige ``SECRET_KEY`` definida.

Por isso ``appmodules/__init__.py`` só expõe ``create_app`` sob demanda
(``__getattr__``); quem importa o pacote não carrega Flask, serviços nem
configuração.
"""

import logging
import os

from flask import Flask, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

try:
	from dotenv import load_dotenv

	load_dotenv()
except ImportError:  # pragma: no cover
	pass

from appmodules.extensions import cache, csrf, limiter
from appmodules.integracao import (
	register_context_processors as register_producao_app_context,
)
from appmodules.mobile import (
	install_mobile_middleware,
	mobile_bp,
	render_page,
)
from appmodules.mobile import (
	register_context_processors as register_mobile_context,
)
from appmodules.repositories import CentraisRepository
from appmodules.routes.auth_routes import auth_bp
from appmodules.routes.admin_routes import admin_bp
from appmodules.routes.centrais_routes import centrais_bp
from appmodules.routes.os_routes import os_bp
from appmodules.routes.producao_routes import producao_bp
from appmodules.producao_web import register_in_app as register_producao_setor
from appmodules.routes.compras_routes import compras_bp
from appmodules.routes.ferramentas_routes import ferramentas_bp
from appmodules.routes.webhook_routes import webhook_bp
from appmodules.services import NotificationService, SheetsService, UserService
from appmodules.services.whatsapp_webhook_service import WhatsAppWebhookService
from config import Config

logger = logging.getLogger(__name__)



def _load_dotenv() -> None:
	"""Carrega .env quando python-dotenv estiver disponível."""
	return None


def _build_services():
	"""Cria os serviços da aplicação, preservando indisponibilidade do Sheets."""
	creds_file = os.path.join(
		os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "credentials.json"
	)
	try:
		sheets_service = SheetsService(
			creds_file,
			Config.SHEETS.SHEET_ID,
			Config.SHEETS.SHEET_TAB,
			Config.SHEETS.SHEET_HORARIO_TAB,
			Config.SHEETS.SHEET_USUARIOS_TAB,
			Config.SHEETS.SHEET_PRODUCAO_TAB,
		)
		user_service = UserService(sheets_service)
		centrais_repository = CentraisRepository(sheets_service)
		logger.info("Serviços inicializados com sucesso")
	except (RuntimeError, OSError, ValueError, TypeError):
		logger.exception("Erro ao inicializar serviços")
		return None, None, None

	return sheets_service, user_service, centrais_repository


def _configure_error_handlers(app: Flask) -> None:
	@app.errorhandler(404)
	def page_not_found(error):
		logger.warning("Página não encontrada: %s", request.url)
		return render_page("erro.html", mensagem="Página não encontrada."), 404

	@app.errorhandler(500)
	def internal_server_error(error):
		logger.exception("Erro interno do servidor")
		return render_page("erro.html", mensagem="Erro interno do servidor."), 500

	@app.errorhandler(Exception)
	def handle_exception(error):
		if hasattr(error, "code"):
			return error

		logger.exception("Erro não tratado")
		return render_page("erro.html", mensagem="Ocorreu um erro inesperado."), 500


def _avisar_configuracao_webhook(app_env: str) -> None:
	"""Falha cedo quando o webhook está ligado sem as credenciais necessárias.

	Sem ``WHATSAPP_WEBHOOK_SECRET`` não há como validar a assinatura HMAC, então
	a rota recusaria toda requisição. Em produção isso é erro de configuração e
	o app não deve subir; em desenvolvimento fica só o aviso.
	"""

	habilitado = os.getenv("WHATSAPP_WEBHOOK_ENABLED", "false").lower() == "true"
	if not habilitado:
		return

	token = os.getenv("WHATSAPP_WEBHOOK_TOKEN", "").strip()
	segredo = os.getenv("WHATSAPP_WEBHOOK_SECRET", "").strip()

	if not token:
		logger.warning(
			"Webhook WhatsApp habilitado mas WHATSAPP_WEBHOOK_TOKEN não configurado."
		)
		return
	if segredo:
		logger.info("Webhook WhatsApp configurado com secret válido")
		return

	if app_env == "production":
		logger.critical(
			"FALHA CRÍTICA DE SEGURANÇA: WHATSAPP_WEBHOOK_SECRET não configurado em PRODUÇÃO."
		)
		raise RuntimeError(
			"WHATSAPP_WEBHOOK_SECRET é obrigatório em produção quando webhook está habilitado."
		)
	logger.warning(
		"AVISO DE SEGURANÇA: WHATSAPP_WEBHOOK_SECRET não configurado (ambiente não-produção)."
	)


def create_app(config_object=None):
	"""Cria uma instância Flask configurada para produção ou testes."""
	_load_dotenv()
	logging.basicConfig(
		level=getattr(logging, Config.LOGGING.LEVEL.upper(), logging.INFO),
		format=Config.LOGGING.FORMAT,
	)

	app = Flask(
		__name__,
		template_folder="../templates",
		static_folder="../static",
	)
	# Carrega a configuração padrão **sempre** e depois aplica o que veio de
	# fora. Antes, passar um dicionário trocava a configuração base inteira
	# (sumia o SECRET_KEY e o CSRF quebrava) em vez de apenas sobrescrevê-la.
	app.config.from_object(Config.FLASK)
	app.config.from_object(Config.CACHE)
	app.config.from_object(Config.PRODUCAO_APP)
	if isinstance(config_object, dict):
		app.config.update(config_object)
	elif config_object is not None:
		app.config.from_object(config_object)

	csrf.init_app(app)
	cache.init_app(app)

	app_env = os.getenv("APP_ENV", os.getenv("FLASK_ENV", "production"))
	app.config["APP_ENV"] = app_env

	# Atrás de proxy (Render, ngrok, Cloudflare) ``request.remote_addr`` é o IP do
	# proxy: sem o ProxyFix todo mundo cai no mesmo balde de rate limit e o log
	# perde o cliente real. Ativado só quando a variável existe, para não
	# confiar em cabeçalhos encaminhados em servidor exposto direto.
	proxies = os.getenv("TRUST_PROXY_HOPS", "").strip()
	if proxies.isdigit() and int(proxies) > 0:
		app.wsgi_app = ProxyFix(
			app.wsgi_app, x_for=int(proxies), x_proto=int(proxies), x_host=int(proxies)
		)
		logger.info("ProxyFix ativo (%s hop(s) de confiança)", proxies)

	if limiter is not None:
		try:
			tipo_cache = Config.CACHE.CACHE_TYPE.lower()
			if tipo_cache == "rediscache":
				app.config.setdefault(
					"RATELIMIT_STORAGE_URI", Config.CACHE.CACHE_REDIS_URL
				)
			elif app.config.get("RATELIMIT_STORAGE_URI") is None:
				app.config["RATELIMIT_STORAGE_URI"] = "memory://"
				logger.warning(
					"Rate limit usando armazenamento em memória: cada worker do "
					"gunicorn tem o seu próprio balde. Configure REDIS_URL em produção."
				)
			limiter.init_app(app)
			app.config["limiter"] = limiter
			logger.info("Flask-Limiter inicializado")
		except (RuntimeError, ValueError, TypeError) as exc:  # pragma: no cover
			app.config["limiter"] = None
			logger.warning("Falha ao iniciar Flask-Limiter: %s", exc)
	else:
		app.config["limiter"] = None
		logger.warning(
			"Flask-Limiter não disponível. Instale 'Flask-Limiter' para habilitar rate limiting."
		)

	sheets_service, user_service, centrais_repository = _build_services()
	# ``setdefault``: quem chamou ``create_app({...})`` pode injetar serviços
	# falsos (testes) sem que a inicialização real os sobrescreva.
	for chave, valor in {
		"sheets_service": sheets_service,
		"user_service": user_service,
		"centrais_repository": centrais_repository,
		"notification_service": NotificationService,
		"webhook_service": WhatsAppWebhookService(sheets_service=sheets_service),
	}.items():
		app.config.setdefault(chave, valor)

	@app.before_request
	def check_services_availability():
		# O shell do app mobile (manifest, service worker e tela offline) precisa
		# continuar acessível mesmo com o Sheets fora do ar — assim o PWA instala e
		# mostra o aviso de indisponibilidade em vez de falhar silenciosamente.
		recursos_pwa = {
			"mobile.manifest",
			"mobile.service_worker",
			"mobile.offline",
			"mobile.instalar",
		}
		if request.endpoint and (
			request.endpoint.startswith("static")
			or request.endpoint == "favicon"
			or request.endpoint in recursos_pwa
			or request.endpoint.startswith("producao_setor.")
			# O healthcheck precisa responder JSON mesmo sem Sheets: é o que o
			# monitor (Render/uptime) consulta para saber o que está fora.
			or request.endpoint == "os.health"
			# O webhook também é isento: ele não lê o Sheets para responder 403.
			or request.endpoint == "webhook.webhook_whatsapp"
		):
			return None

		if app.config.get("sheets_service") is None:
			logger.warning(
				"Serviço indisponível ao acessar endpoint: %s",
				request.endpoint or request.path,
			)
			if (
				request.path.startswith("/api/")
				or request.is_json
				or request.headers.get("X-Requested-With") == "XMLHttpRequest"
			):
				return jsonify(
					{"erro": "Serviço temporariamente indisponível", "status": 503}
				), 503
			return (
				render_template(
					"erro.html", mensagem="Serviço temporariamente indisponível"
				),
				503,
			)

	_avisar_configuracao_webhook(app_env)

	app.register_blueprint(auth_bp)
	app.register_blueprint(admin_bp)
	app.register_blueprint(os_bp)
	app.register_blueprint(centrais_bp)
	app.register_blueprint(producao_bp)
	register_producao_setor(app)
	app.register_blueprint(compras_bp)
	app.register_blueprint(ferramentas_bp)
	app.register_blueprint(webhook_bp)
	app.register_blueprint(mobile_bp)

	# O webhook é chamado pelo provedor (Meta), não por um navegador: não existe
	# token CSRF em jogo. A autenticidade vem da assinatura HMAC validada na
	# própria rota — sem esta isenção o Flask-WTF barraria todo POST com 400.
	csrf.exempt(webhook_bp)

	# App mobile (PWA): prefixo /m + helpers de contexto usados pelos templates.
	# As rotas continuam exatamente as mesmas — só o template muda no modo app.
	install_mobile_middleware(app)
	register_mobile_context(app)

	# Atalho para o app dedicado de produção (por setor) em todas as telas.
	# É só um link: o app de produção tem login, sessão e planilha próprios.
	register_producao_app_context(app)

	configured_limiter = app.config.get("limiter")
	if configured_limiter:
		try:
			app.view_functions["auth.login"] = configured_limiter.limit("5/minute")(
				app.view_functions["auth.login"]
			)
			app.view_functions["auth.cadastro"] = configured_limiter.limit("3/minute")(
				app.view_functions["auth.cadastro"]
			)
		except KeyError:
			logger.warning("Não foi possível aplicar rate limit em rotas de auth.")
		try:
			app.view_functions["webhook.webhook_whatsapp"] = configured_limiter.limit("10/minute")(
				app.view_functions["webhook.webhook_whatsapp"]
			)
		except KeyError:
			logger.warning("Não foi possível aplicar rate limit ao webhook WhatsApp.")

	_configure_error_handlers(app)
	return app
