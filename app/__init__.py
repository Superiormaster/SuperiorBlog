from flask import Flask, request, url_for, redirect, session, flash, has_request_context, Response, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from config import Config
from app.routes.public import public_bp
from app.routes.admin import admin_bp
from app.routes.caption import caption_bp
from app.routes.billing import billing_bp
from app.routes.ads import ads_bp
from uuid import uuid4
from app.extensions import db, login_manager, cache, csrf, mail
from flask_login import current_user
from flask_migrate import Migrate
from app.models import Category, Post, User
from app.forms import UserLoginForm
import os, pytz
from app.utils.db_helpers import safe_commit
from app.utils.cache_manager import (
    init_cache,
    should_update_last_seen,
    should_record_page_view,
    should_check_daily_tokens,
    get_nav_categories,
    get_breaking_post,
)
from app.utils.AdService import get_active_ads
from app.forms import SubscribeForm
from datetime import datetime, UTC, date

migrate = Migrate()

def create_app():
    app = Flask(__name__,
    template_folder="templates" ) 
    app.config.from_object(Config)

    database_url = os.getenv("DATABASE_URL", "sqlite:///blog.db")
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url

    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
        "pool_timeout": 30,
    }

    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)
    csrf.init_app(app)
    init_cache(app)
    mail.init_app(app)

    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(caption_bp)
    app.register_blueprint(billing_bp)
    app.register_blueprint(ads_bp)

    @app.route("/sw.js")
    def monetag_sw():
        return send_from_directory(
            app.static_folder,
            "sw.js",
            mimetype="application/javascript"
        )

    @login_manager.user_loader
    def load_user(user_id):
        if not user_id or user_id == "None":
            return None
        return User.query.get(int(user_id))

    # Unauthorized handler
    @login_manager.unauthorized_handler
    def unauthorized():
        flash("Please log in to continue.", "warning")
        return redirect(url_for("public.user_login"))

    # SAFE context processors (no crash)
    @app.context_processor
    def inject_globals():
        nav_categories = []
        breaking_post = None
        try:
            nav_categories = get_nav_categories(
                lambda: Category.query.order_by(Category.name).all()
            )
  
            breaking_post = get_breaking_post(
                lambda: Post.query.filter_by(
                    is_published=True
                ).order_by(Post.created_at.desc()).first()
            )
        except Exception:
            pass  # Will return empty list / None if tables not ready

        return {
            "nav_categories": nav_categories,
            "breaking": breaking_post
        }

    @app.before_request
    def redirect_to_www():
        host = request.host.split(":")[0]  # ignore port
        if host == "superiornews.app":
            url = request.url.replace("superiornews.app", "www.superiornews.app", 1)
            return redirect(url, code=301)

    @app.context_processor
    def inject_year():
        return {'year': datetime.now().year}

    @app.context_processor
    def inject_newsletter_form():
        return {
            "newsletter_form": SubscribeForm()
        }

    @app.template_filter("localtime")
    def localtime_filter(utc_dt):
        if not utc_dt:
            return ""
    
        nigeria = pytz.timezone("Africa/Lagos")
        return utc_dt.replace(tzinfo=pytz.utc).astimezone(nigeria)

    @app.template_filter("datetimeformat")
    def datetimeformat(value, format="%B %d, %Y %I:%M %p"):
      if value is None:
        return ""
      return value.strftime(format)

    @app.context_processor
    def inject_ads():
        return dict(get_active_ads=get_active_ads)

    @app.before_request
    def reset_daily_tokens():
    
        if not current_user.is_authenticated:
            return
    
        user_id = current_user.id
    
        # Redis prevents repeated database checks throughout the day.
        if not should_check_daily_tokens(user_id):
            return
    
        today = datetime.now(UTC).date()
    
        # Database remains the source of truth.
        if current_user.last_token_reset != today:
    
            current_user.tokens = 5
            current_user.last_token_reset = today
    
            safe_commit()

    @app.context_processor
    def inject_login_form():
      if not has_request_context():
        return {}
      return dict(login_form=UserLoginForm())
    
    @app.before_request
    def require_profile_completion():
    # Not logged in? No restriction.
      if not current_user.is_authenticated:
        return
    
      # Profile already completed? No restriction.
      if current_user.profile_completed:
        return
    
      # Safety: request.endpoint can be None
      if request.endpoint is None:
        return
    
      allowed_endpoints = {
        "public.profile_setup",
        "public.user_dashboard",
        "caption.caption",
        "public.logout",
        "public.user_login",
        "public.google_one_tap",
        "public.google_callback",
        "public.google_login",
        "public.upload_image_route"
      }
    
      if request.endpoint in allowed_endpoints:
        return
    
      # Allow static files
      if request.endpoint.startswith("static"):
        return
    
      # Allow auth & admin blueprints entirely
      if request.blueprint == "admin":
        return
    
      # Otherwise force profile setup
      return redirect(url_for("public.profile_setup"))
    
    return app