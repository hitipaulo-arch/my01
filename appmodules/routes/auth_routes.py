"""Rotas de autenticação."""

import os
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    request,
    redirect,
    url_for,
    session,
    flash,
    current_app,
)
from appmodules.models import ValidadorUsuario
from appmodules.models.usuario import Role
from appmodules.mobile import render_page

auth_bp = Blueprint("auth", __name__)


def destino_interno(valor: str | None, padrao: str) -> str:
    """Devolve ``valor`` somente se for um caminho deste site.

    ``str.startswith("/")`` não basta: ``//evil.com`` passa no teste e o
    navegador trata como URL absoluta (open redirect). Aqui exigimos caminho
    relativo de verdade — sem esquema e sem host.
    """

    alvo = str(valor or "").strip()
    if not alvo or not alvo.startswith("/") or alvo.startswith("//"):
        return padrao
    partes = urlsplit(alvo)
    if partes.scheme or partes.netloc:
        return padrao
    return alvo


def cadastro_aberto() -> bool:
    """Cadastro público é opt-in (``ALLOW_PUBLIC_REGISTRATION=true``).

    Antes, qualquer pessoa com a URL criava um usuário direto na aba
    "Usuários" da planilha — e ganhava acesso de leitura ao sistema.
    """

    return os.getenv("ALLOW_PUBLIC_REGISTRATION", "false").strip().lower() in (
        "1",
        "true",
        "sim",
        "yes",
        "on",
    )


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Página de login do sistema."""
    if "usuario" in session:
        return redirect(url_for("os.homepage"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        user_service = current_app.config.get("user_service")
        if not user_service:
            flash("Serviço de usuários não disponível.", "danger")
            return render_page("login.html", erro="Erro interno")

        usuario = user_service.get_usuario(username)
        if not usuario:
            return render_page("login.html", erro="Usuário ou senha inválidos.")

        # Verifica senha
        if usuario.verificar_senha(password):
            session["usuario"] = usuario.username
            session["role"] = usuario.role
            session.permanent = True
            flash(f"Bem-vindo, {username}!", "success")

            padrao = (
                url_for("producao.producao")
                if usuario.role in ("operador", "visualizador")
                else url_for("os.homepage")
            )
            return redirect(destino_interno(request.args.get("next"), padrao))

        return render_page("login.html", erro="Usuário ou senha inválidos.")

    return render_page("login.html")


@auth_bp.route("/logout")
def logout():
    """Faz logout do usuário."""
    usuario = session.get("usuario", "Usuário")
    session.clear()
    flash(f"Logout realizado com sucesso. Até logo, {usuario}!", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/cadastro", methods=["GET", "POST"])
def cadastro():
    """Página de cadastro de novos usuários (se habilitado pelo gestor)."""
    if not cadastro_aberto():
        # A página continua abrindo (é um link do menu), mas não cria conta:
        # quem provisiona usuário é a gestão, na tela Usuários.
        return render_page(
            "cadastro.html",
            erro=(
                "O cadastro público está desativado. Peça a um administrador "
                "para criar a sua conta na tela Usuários."
            ),
        )

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        confirm_password = request.form.get("confirm_password", "").strip()

        validacao = ValidadorUsuario.validar_cadastro(
            username, password, confirm_password
        )
        if not validacao.valido:
            return render_page("cadastro.html", erro=" ".join(validacao.erros))

        user_service = current_app.config.get("user_service")
        if not user_service:
            flash("Serviço de usuários não disponível.", "danger")
            return render_page("cadastro.html", erro="Erro interno")

        if user_service.get_usuario(username):
            return render_page("cadastro.html", erro="Usuário já existe.")

        if user_service.criar_usuario(username, password, Role.VISUALIZADOR.value):
            flash(
                "Cadastro realizado com sucesso! Você pode fazer login agora.",
                "success",
            )
            return redirect(url_for("auth.login"))
        else:
            return render_page("cadastro.html", erro="Erro ao criar usuário.")

    return render_page("cadastro.html")
