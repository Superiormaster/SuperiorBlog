from collections import OrderedDict, defaultdict
from datetime import datetime, UTC, timedelta
from urllib.parse import quote, urlparse
import os
import re
import secrets
import time
import traceback
import uuid
import hmac

import requests
from urllib.parse import urljoin, urlparse
from app.extensions import cache
from requests.exceptions import ConnectionError
from bs4 import BeautifulSoup
from app.utils.email_verification import send_verification_email

from flask import (
    Blueprint,
    request,
    render_template,
    redirect,
    url_for,
    session,
    jsonify,
    current_app,
    flash,
    make_response,
    abort,
)

from flask_sqlalchemy.pagination import Pagination
from app.utils.pagination import CachedPagination

from app.utils.cache_manager import (
    get_cached_value,
    versioned_cache_key,
    invalidate_all_post_caches,
    invalidate_user_dashboard,
    invalidate_admin_dashboard,
    invalidate_homepage_cache,
)
from flask_login import (
    login_user,
    logout_user,
    current_user,
    login_required,
)

from sqlalchemy import (
    and_,
    desc,
    distinct,
    func,
    or_,
)
from sqlalchemy.orm import load_only, joinedload, selectinload

from google.oauth2 import id_token
from google.auth.transport import requests as google_requests

from cloudinary.exceptions import Error as CloudinaryError

from app.models import (
    Post,
    Comment,
    Like,
    Subscriber,
    ContactMessage,
    Reply,
    Category,
    User,
    AppSettings,
    Tag,
    post_tags,
    Label,
    ProfileVisit,
    FootballCache,
    PageView,
    Ad,
)

from app.services.superior_ads import (
    get_superior_ad,
    make_ad_tracking_context,
)

from app.moderation.engine import auto_moderate
from app.moderation.rules import CATEGORY_RULES
from app.moderation.spam import is_spam
from app.moderation.grammar import grammar_score
from app.moderation.duplicate import hash_content

from app.utils.helper import process_tags, get_related_posts
from app.utils.cloudinary_helper import upload_image_file
from app.utils.adInjector import inject_inpost_content
from app.utils.email import send_email
from app.utils.admin_email import send_welcome_email
from app.utils.decorators import generate_unique_slug
from app.utils.db_helpers import safe_commit

from app.extensions import db, cache, csrf

from app.forms import (
    UserLoginForm,
    UserRegisterForm,
    ChangePasswordForm,
    PostForm,
    ProfileForm,
    DeletePostForm,
    SubmitPostForm,
    ResetPasswordForm,
    ForgotPasswordForm,
    SubscribeForm,
)

public_bp = Blueprint(
    "public",
    __name__,
    template_folder="../templates/user",
)

# --------------------------------------------------
# PUBLIC CACHE HELPERS
# --------------------------------------------------

PUBLIC_CACHE_TIMEOUT = 60
HOMEPAGE_CACHE_TIMEOUT = 60
CATEGORY_CACHE_TIMEOUT = 120
TAG_CACHE_TIMEOUT = 120


def clear_public_content_cache(category_id=None):
    keys = (
        "public_homepage_categories",
        "public_popular_tags",
        "public_homepage_data",
        "public_breaking_posts",
        "public_latest_posts",
        "public_popular_posts",
    )

    for key in keys:
        try:
            cache.delete(key)
        except Exception:
            current_app.logger.exception(
                "Failed to invalidate public cache: %s",
                key,
            )

    if category_id is not None:
        try:
            cache.delete(
                f"public_category_trending_ids_{category_id}"
            )
        except Exception:
            current_app.logger.exception(
                "Failed to invalidate trending cache for category %s",
                category_id,
            )

def generate_google_username(name):
    base = re.sub(
        r"[^a-zA-Z0-9_]",
        "",
        (name or "").replace(" ", "_")
    ).strip("_").lower()

    base = base[:20] or "user"

    username = base

    while User.query.filter_by(username=username).first():
        username = f"{base[:20]}_{uuid.uuid4().hex[:6]}"

    return username

def has_generic_username(username):
    return bool(
        re.fullmatch(r"user[_-]?\d+", username or "", re.IGNORECASE)
    )

def require_custom_username():
    if has_generic_username(current_user.username):
        flash(
            "Please update your temporary username before creating or publishing posts. "
            "Visit your profile and choose a unique username to continue.",
            "warning"
        )
        return False

    return True

def get_cached_value(key, timeout, loader):
    """
    Return cached data when available.

    If the cache is unavailable, load fresh data instead.
    """
    try:
        value = cache.get(key)

        if value is not None:
            return value
    except Exception:
        current_app.logger.exception(
            "Cache read failed for key: %s",
            key,
        )

    value = loader()

    try:
        cache.set(key, value, timeout=timeout)
    except Exception:
        current_app.logger.exception(
            "Cache write failed for key: %s",
            key,
        )

    return value

def validate_tribe_url(url):
    if not url:
        return True

    parsed = urlparse(url)

    return (
        parsed.scheme == "https"
        and parsed.netloc
    )
  
def track_login(user):
    user.login_count = (user.login_count or 0) + 1
    user.last_login = datetime.now(UTC)
    safe_commit()

@public_bp.route("/test_session")
def test_session():
    session['test'] = 'ok'
    return f"Session test: {session.get('test')}"

@public_bp.route('/register', methods=['GET', 'POST'])
def user_register():

    if current_user.is_authenticated:
        return redirect(url_for('public.index'))

    form = UserRegisterForm()

    if form.validate_on_submit():

        username = form.username.data.strip()
        email = form.email.data.strip().lower()

        existing_user = User.query.filter(
            (User.username == username) |
            (User.email == email)
        ).first()

        if existing_user:
            flash(
                "Username or email already exists. Please choose another.",
                "danger"
            )
            return redirect(url_for('public.user_register'))

        user = User(
            username=username,
            email=email,
            email_verified=False
        )

        user.set_password(form.password.data)

        db.session.add(user)
        db.session.flush()

        if not safe_commit():
            flash(
                "Error creating account. Please try again.",
                "danger"
            )
            return redirect(url_for('public.user_register'))

        email_sent = send_verification_email(user)

        if email_sent:
            flash(
                "Account created! Check your email and click the verification link before logging in.",
                "success"
            )
        else:
            flash(
                "Your account was created, but we could not send the verification email. Please request another verification email.",
                "warning"
            )

        return redirect(url_for('public.verification_pending'))

    return render_template(
        'user/register.html',
        form=form
    )

@public_bp.route("/verify-email/<token>")
def verify_email(token):

    user = User.verify_email_token(token)

    if not user:
        flash(
            "This verification link is invalid or has expired. Please request another one.",
            "danger"
        )
        return redirect(
            url_for("public.resend_verification")
        )

    if user.email_verified:
        flash(
            "Your email has already been verified. You can log in.",
            "info"
        )
        return redirect(url_for("public.user_login"))

    user.email_verified = True
    user.email_verified_at = datetime.now(UTC)

    if not safe_commit():
        flash(
            "We could not verify your email. Please try again.",
            "danger"
        )
        return redirect(url_for("public.user_login"))

    flash(
        "Your email has been successfully verified. You can now log in.",
        "success"
    )

    return redirect(url_for("public.user_login"))

@public_bp.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():

    if current_user.is_authenticated:
        return redirect(url_for("public.user_dashboard"))

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()

        if email:
            user = User.query.filter_by(email=email).first()

            if user and not user.email_verified:

                email_sent = send_verification_email(user)

                if email_sent:
                    flash(
                        "If your account requires verification, a new link has been sent.",
                        "success"
                    )
                else:
                    flash(
                        "We could not send the email. Please try again later.",
                        "warning"
                    )
            else:
                flash(
                    "If your account requires verification, a new link has been sent.",
                    "success"
                )

        else:
            flash("Please enter your email address.", "danger")

        return redirect(url_for("public.resend_verification"))

    return render_template("user/resend_verification.html")

@public_bp.route("/verification-pending")
def verification_pending():
    return render_template("user/verification_pending.html")

@public_bp.route('/login', methods=['GET', 'POST'])
def user_login():

    is_ajax = (
        request.is_json or
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    )

    if current_user.is_authenticated:
        if is_ajax:
            return jsonify({
                "success": True,
                "redirect_url": url_for("public.user_dashboard")
            })

        return redirect(url_for("public.user_dashboard"))

    form = UserLoginForm()

    next_page = request.args.get(
        'next',
        url_for('public.user_dashboard')
    )

    if form.validate_on_submit():

        email = form.email.data.strip().lower()

        user = User.query.filter_by(email=email).first()

        # Validate credentials
        if not user or not user.check_password(form.password.data) or user.is_admin:

            msg = (
                "No account found. Please sign up."
                if not user
                else "Incorrect email or password."
            )

            if is_ajax:
                return jsonify({
                    "success": False,
                    "message": msg
                }), 401

            flash(msg, "error")

            return redirect(
                url_for('public.user_login', next=next_page)
            )

        # Require email verification
        if not user.email_verified:

            if is_ajax:
                return jsonify({
                    "success": False,
                    "message": "Please verify your email before logging in.",
                    "verification_required": True,
                    "redirect_url": url_for("public.verification_pending")
                }), 403

            flash(
                "Please verify your email before logging in. Check your inbox.",
                "warning"
            )

            return redirect(
                url_for("public.verification_pending")
            )

        # Authenticate user
        login_user(
            user,
            remember=form.remember_me.data
        )

        track_login(user)

        # AJAX / modal login response
        if is_ajax:
            return jsonify({
                "success": True,
                "message": "Login successful!",
                "redirect_url": url_for("public.user_dashboard")
            })

        # Normal browser login
        flash("Logged in successfully!", "success")

        return redirect(url_for("public.user_dashboard"))

    # Form validation failed
    if is_ajax:
        return jsonify({
            "success": False,
            "message": "Please enter valid login details."
        }), 400

    return render_template(
        'user/login.html',
        form=form,
        GOOGLE_CLIENT_ID=current_app.config["GOOGLE_CLIENT_ID"]
    )

@public_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    form = ForgotPasswordForm()

    if form.validate_on_submit():

        email = form.email.data.strip().lower()

        user = User.query.filter_by(email=email).first()

        # Use the same response regardless of whether the email exists.
        if user:

            token = user.generate_reset_token()

            reset_url = url_for(
                "public.reset_password",
                token=token,
                _external=True
            )

            html_content = render_template(
                "emails/reset_password.html",
                reset_url=reset_url,
                expiry_hours=1
            )

            result = send_email(
                to=user.email,
                subject="Reset Your Superior News Password",
                html_content=html_content,
                text_content=(
                    "Reset your Superior News password using this link: "
                    f"{reset_url}"
                )
            )

            if not isinstance(result, dict) or not result.get("success"):
                current_app.logger.error(
                    "Password reset email failed for %s",
                    user.id
                )

        flash(
            "If that email is registered, you will receive password reset instructions.",
            "info"
        )

        return redirect(url_for("public.user_login"))

    return render_template(
        "user/forgot_password.html",
        form=form
    )

@public_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    token = token or request.form.get("token")
  
    user = User.verify_reset_token(token)
    if not user:
        flash("Invalid or expired token", "danger")
        return redirect(url_for("public.user_login"))

    form = ResetPasswordForm()
    if form.validate_on_submit():
        user.set_password(form.password.data)
        if not safe_commit():
          print("Failed to reset password")
        flash("Your password has been reset. Please log in", "success")
        return redirect(url_for("public.user_login"))

    return render_template("user/reset_password.html", token=token, form=form)

@public_bp.route('/change-password', methods=['GET', 'POST'])
@login_required
def user_change_password():
    form = ChangePasswordForm()
    if form.validate_on_submit():
        if not current_user.check_password(form.current_password.data):
            flash("Current password is incorrect.", "danger")
        else:
            current_user.set_password(form.new_password.data)
            if not safe_commit():
              print("Failed to change password")
            flash("Password updated successfully!", "success")
            return redirect(url_for('public.user_dashboard'))
    return render_template('user/change_password.html', form=form)

def is_safe_next_url(target):
  if not target:
    return False
  
  ref_url = urlparse(request.host_url)
  test_url = urlparse(urljoin(request.host_url, target))
  
  return (
      test_url.scheme in ("http", "https")
      and ref_url.netloc == test_url.netloc
  )

@public_bp.route("/profile/setup", methods=["GET", "POST"])
@login_required
def profile_setup():

    next_page = request.args.get(
        "next",
        url_for("public.user_dashboard")
    )
    
    if not is_safe_next_url(next_page):
        next_page = url_for("public.user_dashboard")
    
    if current_user.profile_completed:
        return redirect(next_page)
    
    form = ProfileForm(obj=current_user)
    
    if form.validate_on_submit():
    
        username = form.username.data.strip()
    
        # Prevent generic usernames such as user1352.
        if has_generic_username(username):
            flash(
                "Please choose a personal username instead of your temporary username.",
                "warning"
            )
            return render_template(
                "user/profile_setup.html",
                form=form,
                user=current_user
            )
    
        existing_user = User.query.filter(
            User.username.ilike(username),
            User.id != current_user.id
        ).first()
    
        if existing_user:
            flash("This username is already taken.", "danger")
            return render_template(
                "user/profile_setup.html",
                form=form,
                user=current_user
            )
    
        form.populate_obj(current_user)
    
        current_user.username = username
        current_user.profile_completed = True
    
        if not safe_commit():
            flash(
                "Unable to save your profile. Please try again.",
                "danger"
            )
            return redirect(url_for("public.profile_setup"))
    
        flash("Your profile has been created successfully!", "success")
    
        return redirect(next_page)
    
    return render_template(
        "user/profile_setup.html",
        form=form,
        user=current_user
    )

@public_bp.route("/profile/<username>")
@login_required
@csrf.exempt
def user_profile(username):
    user = User.query.filter_by(
        username=username
    ).first_or_404()

    is_owner = current_user.id == user.id

    # Do not count the owner's visits to their own profile.
    if not is_owner:
        try:
            visit = ProfileVisit(
                visited_user_id=user.id,
                visitor_id=current_user.id,
            )

            db.session.add(visit)

            if not safe_commit():
                current_app.logger.error(
                    "Failed to record profile visit for user %s",
                    user.id,
                )

        except Exception:
            db.session.rollback()

            current_app.logger.exception(
                "Error recording profile visit"
            )

    return render_template(
        "user/profile.html",
        user=user,
        is_owner=is_owner,
    )

@public_bp.route("/profile/edit", methods=["GET", "POST"])
@login_required
def edit_profile():

    form = ProfileForm(obj=current_user)
    
    if form.validate_on_submit():
    
        username = form.username.data.strip()
    
        if has_generic_username(username):
            flash(
                "Please choose a personal username instead of a temporary username.",
                "warning"
            )
            return render_template(
                "user/edit_profile.html",
                form=form
            )
    
        existing_user = User.query.filter(
            User.username.ilike(username),
            User.id != current_user.id
        ).first()
    
        if existing_user:
            flash("This username is already taken.", "danger")
            return render_template(
                "user/edit_profile.html",
                form=form
            )
    
        form.populate_obj(current_user)
        current_user.username = username
    
        if not safe_commit():
            flash(
                "Unable to update your profile. Please try again.",
                "danger"
            )
            return redirect(url_for("public.edit_profile"))
    
        flash("Your profile has been updated successfully!", "success")
    
        return redirect(
            url_for(
                "public.user_profile",
                username=current_user.username
            )
        )
    
    return render_template(
        "user/edit_profile.html",
        form=form
    )

def calculate_growth(current, previous):
    if previous == 0 and current > 0:
        return 100
    if previous > 0:
        return round(((current - previous) / previous) * 100, 2)
    return 0

@public_bp.route("/analysis/", defaults={"page_path": None})
@public_bp.route('/analysis/<path:page_path>')
@login_required
def user_analysis(page_path):
    try:
      range_days = int(request.args.get("range", "30"))
    except (TypeError, ValueError):
       range_days = 7
    now = datetime.utcnow()

    if range_days not in [7, 30]:
        range_days = 30
    
    start_date = now - timedelta(days=range_days)

        # Only retrieve posts created during the selected period.
    posts = (
        Post.query
        .filter(
            Post.user_id == current_user.id,
            Post.created_at >= start_date,
        )
        .order_by(Post.created_at.desc())
        .all()
    )

    post_ids = [post.id for post in posts]
    no_of_posts = len(posts)

    total_views = sum(post.views or 0 for post in posts)
    total_read_time = sum(post.read_time or 0 for post in posts)
    total_shares = sum(post.shares or 0 for post in posts)

    # Aggregate likes in one database query.
    likes_map = {}

    if post_ids:
        likes_map = dict(
            db.session.query(
                Like.post_id,
                func.count(Like.id),
            )
            .filter(Like.post_id.in_(post_ids))
            .group_by(Like.post_id)
            .all()
        )

    total_likes = sum(likes_map.values())

    # Count replies through SQL rather than loading every reply.
    total_replies = 0

    if post_ids:
        total_replies = (
            db.session.query(func.count(Reply.id))
            .join(Comment, Reply.comment_id == Comment.id)
            .filter(Comment.post_id.in_(post_ids))
            .scalar()
        ) or 0

    profile_visits = (
        ProfileVisit.query
        .filter_by(visited_user_id=current_user.id)
        .count()
    )

    # ✅ Average time per view
    pageview_query = db.session.query(
        func.coalesce(func.sum(PageView.read_time), 0)
    )
    
    if page_path:
        pageview_query = pageview_query.filter(PageView.path == page_path)

    total_time_minutes = pageview_query.filter(
        PageView.created_at >= datetime.utcnow() - timedelta(days=range_days)
    ).scalar()

    # Previous period
    previous_views = previous_likes = previous_read_time =  previous_posts_count = 0
    engagement_rate = 0
    previous_shares = 0
    previous_avg_read_time = previous_engagement_rate = 0
    engagement_rate_growth = 0
    previous_profile_visits = previous_total_replies = previous_total_shares = 0

    period_length = now - start_date
    prev_start = start_date - period_length

    previous_posts_query = Post.query.filter(
        Post.user_id == current_user.id,
        Post.created_at >= prev_start,
        Post.created_at < start_date,
    )

    previous_posts = previous_posts_query.all()
    previous_post_ids = [post.id for post in previous_posts]

    previous_posts_count = len(previous_posts)

    previous_views = sum(
        post.views or 0
        for post in previous_posts
    )

    previous_read_time = sum(
        post.read_time or 0
        for post in previous_posts
    )

    previous_total_shares = sum(
        post.shares or 0
        for post in previous_posts
    )

    previous_likes = 0
    previous_total_replies = 0

    if previous_post_ids:
        previous_likes = (
            db.session.query(func.count(Like.id))
            .filter(Like.post_id.in_(previous_post_ids))
            .scalar()
        ) or 0

        previous_total_replies = (
            db.session.query(func.count(Reply.id))
            .join(Comment, Reply.comment_id == Comment.id)
            .filter(Comment.post_id.in_(previous_post_ids))
            .scalar()
        ) or 0

    previous_profile_visits = (
        ProfileVisit.query
        .filter(
            ProfileVisit.visited_user_id == current_user.id,
            ProfileVisit.created_at >= prev_start,
            ProfileVisit.created_at < start_date,
        )
        .count()
    )

    previous_total_engagements = (
        previous_likes
        + previous_total_replies
        + previous_total_shares
    )

    previous_engagement_rate = (
        round(
            previous_total_engagements / previous_views * 100,
            2,
        )
        if previous_views
        else 0
    )

    previous_avg_read_time = (
        round(previous_read_time / previous_posts_count, 2)
        if previous_posts_count
        else 0
    )

    views_growth = calculate_growth(total_views, previous_views)
    likes_growth = calculate_growth(total_likes, previous_likes)
    read_time_growth = calculate_growth(total_read_time, previous_read_time)
    profile_growth = calculate_growth(profile_visits, previous_profile_visits)
    replies_growth = calculate_growth(total_replies, previous_total_replies)
    shares_growth = calculate_growth(total_shares, previous_total_shares)
    engagement_rate_growth = calculate_growth(
          engagement_rate,
          previous_engagement_rate
      )
    avg_read_time = round(total_read_time / no_of_posts, 2) if no_of_posts else 0
    avg_read_time_growth = calculate_growth(avg_read_time, previous_avg_read_time)
    avg_time_per_view = round(
        total_time_minutes / total_views, 2
    ) if total_views else 0
    posts_growth = calculate_growth(no_of_posts, previous_posts_count)
    total_engagements = total_likes  + total_replies + total_shares
    growth_percentage = calculate_growth(total_engagements, previous_total_engagements)

    engagements_growth = calculate_growth(
        total_engagements, previous_total_engagements
    )

    # Posts per day
    if posts:
        first_date = min(p.created_at for p in posts if p.created_at)
        days_active = max((now - first_date).days, 1)
        posts_per_day = round(no_of_posts / days_active, 2)
    else:
        posts_per_day = 0

    avg_read_time = round(total_read_time / no_of_posts, 2) if no_of_posts else 0
    engagement_rate = round((total_engagements / total_views) * 100, 2) if total_views else 0

    likes_map = dict(
        db.session.query(Like.post_id, func.count(Like.id))
        .group_by(Like.post_id)
        .all()
    )

    best_post = max(
        posts,
        key=lambda p: ((p.views or 0), likes_map.get(p.id, 0)),
        default=None
    )

    # Chart data (sorted)
    daily_views = defaultdict(int)
    daily_likes = defaultdict(int)

    for post in posts:
        if not post.created_at:
            continue

        day = post.created_at.strftime("%Y-%m-%d")

        daily_views[day] += post.views or 0
        daily_likes[day] += likes_map.get(post.id, 0)

    chart_labels = sorted(daily_views.keys())

    views_data = [
        daily_views[day]
        for day in chart_labels
    ]

    likes_data = [
        daily_likes[day]
        for day in chart_labels
    ]

    return render_template(
        "user/analysis.html",
        total_views=total_views,
        total_likes=total_likes,
        total_read_time=total_read_time,
        total_time_minutes=total_time_minutes,
        no_of_posts=no_of_posts,
        posts_per_day=posts_per_day,
        best_post=best_post,
        likes_map=likes_map,
        growth_percentage=growth_percentage,
        chart_labels=chart_labels,
        views_data=views_data,
        likes_data=likes_data,
        profile_visits=profile_visits,
        total_replies=total_replies,
        total_engagements=total_engagements,
        impressions=total_views,
        total_shares=total_shares,

        profile_growth=profile_growth,
        replies_growth=replies_growth,
        views_growth=views_growth,
        likes_growth=likes_growth,
        read_time_growth=read_time_growth,
        posts_growth=posts_growth,
        engagement_rate=engagement_rate,
        engagement_rate_growth=engagement_rate_growth,
        avg_read_time_growth=avg_read_time_growth,
        avg_time_per_view=avg_time_per_view,
        
        engagements_growth=engagements_growth,
        impressions_growth=views_growth,
        shares_growth=shares_growth
    )

@public_bp.route("/post/<int:post_id>/share", methods=["POST"])
@login_required
@csrf.exempt
def share_post(post_id):
    post_exists = db.session.query(
        Post.id
    ).filter(
        Post.id == post_id
    ).first()

    if not post_exists:
        return jsonify({
            "success": False,
            "message": "Post not found.",
        }), 404

    try:
        db.session.query(Post).filter(
            Post.id == post_id
        ).update(
            {
                Post.shares: func.coalesce(Post.shares, 0) + 1,
            },
            synchronize_session=False,
        )

        if not safe_commit():
            return jsonify({
                "success": False,
                "message": "Unable to record share.",
            }), 500

        return jsonify({
            "success": True,
        })

    except Exception:
        db.session.rollback()

        current_app.logger.exception(
            "Failed to increment shares for post %s",
            post_id,
        )

        return jsonify({
            "success": False,
            "message": "Unable to record share.",
        }), 500

@public_bp.route("/dashboard")
@login_required
def user_dashboard():
    delete_form = DeletePostForm()
    submit_form = SubmitPostForm()

    page = max(request.args.get("page", 1, type=int), 1)
    q = request.args.get("q", "").strip()[:150]
    status = request.args.get("status", "all").lower()
    
    def load_dashboard_data():
    
        query = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.status,
                    Post.created_at,
                    Post.rejection_reason,
                    Post.resubmission_count,
                    Post.category_id,
                ),
                joinedload(Post.category).load_only(
                    Category.id,
                    Category.name,
                ),
                selectinload(Post.labels).load_only(
                    Label.id,
                    Label.name,
                ),
            )
            .filter(Post.user_id == current_user.id)
        )
    
        if q:
            query = query.filter(
                Post.title.ilike(f"%{q}%")
            )
    
        if status in ("draft", "rejected", "published"):
            query = query.filter(Post.status == status)
    
        pagination = query.order_by(
            Post.created_at.desc()
        ).paginate(
            page=page,
            per_page=15,
            error_out=False,
        )
    
        return {
            "items": pagination.items,
            "total": pagination.total,
        }
    
    
    dashboard_data = get_cached_value(
        versioned_cache_key(
            f"user_dashboard:{current_user.id}",
            page,
            q,
            status,
        ),
        timeout=86400,
        loader=load_dashboard_data,
    )
    
    posts = CachedPagination(
        items=dashboard_data["items"],
        page=page,
        per_page=15,
        total=dashboard_data["total"],
    )

    return render_template(
        "user/dashboard.html",
        posts=posts,
        q=q,
        status=status,
        delete_form=delete_form,
        submit_form=submit_form,
    )

@public_bp.route(
    "/post/create",
    methods=["GET", "POST"],
    endpoint="create_post"
)
@login_required
def user_create():
    return user_create_or_edit()


@public_bp.route(
    "/post/<int:id>/edit",
    methods=["GET", "POST"],
    endpoint="edit_post"
)
@login_required
def user_edit(id):
    return user_create_or_edit(id)


def user_create_or_edit(id=None):

    if not require_custom_username():
        return redirect(
            url_for(
                "public.user_profile",
                username=current_user.username
            )
        )

    post = None

    if id is not None:
        post = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.user_id,
                    Post.title,
                    Post.content,
                    Post.slug,
                    Post.status,
                    Post.category_id,
                    Post.featured_image,
                    Post.resubmission_count,
                    Post.tribe_url,
                    Post.tribe_title,
                    Post.tribe_description,
                    Post.tribe_button_text,
                ),
                joinedload(Post.category).load_only(
                    Category.id,
                    Category.name,
                ),
                selectinload(Post.labels).load_only(
                    Label.id,
                    Label.name,
                ),
                selectinload(Post.tags).load_only(
                    Tag.id,
                    Tag.name,
                ),
            )
            .filter(
                Post.id == id,
                Post.user_id == current_user.id,
            )
            .first()
        )

        if not post:
            # Check whether the post exists but belongs to someone else.
            exists = db.session.query(
                Post.id
            ).filter(
                Post.id == id
            ).first()

            if exists:
                flash(
                    "You are not allowed to edit this post.",
                    "danger"
                )
            else:
                flash("Post not found.", "danger")

            return redirect(
                url_for("public.user_dashboard")
            )

    form = PostForm(obj=post)

    # Moderation / category rules
    rules = {
        "min_words": 150,
        "good_grammar_score": 60,
        "avoid_words": []
    }

    if post and post.category:
        category_key = post.category.name.lower()
        category_rules = CATEGORY_RULES.get(category_key, {})

        rules.update({
            "min_words": category_rules.get(
                "min_words", 150
            ),
            "avoid_words": category_rules.get(
                "avoid_words", []
            )
        })

    # Block editing published posts
    if post and post.status == "published":
        flash(
            "Published posts cannot be edited.",
            "warning"
        )
        return redirect(
            url_for("public.user_dashboard")
        )

    # Block rejected posts after maximum resubmissions
    if (
        post
        and post.status == "rejected"
        and (post.resubmission_count or 0) >= 2
    ):
        flash(
            "Maximum resubmissions reached.",
            "danger"
        )
        return redirect(
            url_for("public.user_dashboard")
        )

    # Fetch only the fields needed for form choices
    categories = (
        Category.query
        .options(
            load_only(
                Category.id,
                Category.name,
            )
        )
        .order_by(Category.name.asc())
        .all()
    )

    labels = (
        Label.query
        .options(
            load_only(
                Label.id,
                Label.name,
            )
        )
        .order_by(Label.name.asc())
        .all()
    )

    form.category.choices = [
        (category.id, category.name)
        for category in categories
    ]

    form.labels.choices = [
        (label.id, label.name)
        for label in labels
    ]

    # Pre-fill editor on GET
    if request.method == "GET" and post:
        form.category.data = post.category_id

        form.labels.data = [
            label.id for label in post.labels
        ]

        form.tribe_url.data = post.tribe_url or ""
        form.tribe_title.data = post.tribe_title or ""
        form.tribe_description.data = (
            post.tribe_description or ""
        )
        form.tribe_button_text.data = (
            post.tribe_button_text or ""
        )

    if form.validate_on_submit():

        content_html = request.form.get(
            "content", ""
        )

        soup = BeautifulSoup(
            content_html,
            "html.parser"
        )

        text = soup.get_text(
            separator=" "
        ).strip()

        if not text:
            flash(
                "Post content cannot be empty.",
                "danger"
            )

            return render_template(
                "user/create.html",
                form=form,
                rules=rules,
                post=post
            )

        text = re.sub(r"\s+", " ", text)
        word_count = len(text.split())

        if word_count < rules["min_words"]:
            flash(
                f"Post must have at least "
                f"{rules['min_words']} words",
                "danger"
            )

            return render_template(
                "user/create.html",
                form=form,
                rules=rules,
                post=post
            )

        featured_image = request.form.get(
            "featured_image"
        )

        # Create a new post
        if not post:

            if (
                not form.title.data
                or not form.title.data.strip()
            ):
                flash(
                    "Please enter a title before saving.",
                    "error"
                )
                return redirect(request.referrer)

            post = Post(
                user_id=current_user.id,
                title=form.title.data,
                content=content_html.strip(),
                featured_image=featured_image,
                slug=generate_unique_slug(
                    form.title.data
                ),
                content_hash=hash_content(
                    content_html
                ),
                resubmission_count=0,
                status="draft",
                is_published=False,
                tribe_url=(
                    form.tribe_url.data.strip()
                    if form.tribe_url.data
                    else None
                ),
                tribe_title=(
                    form.tribe_title.data.strip()
                    if form.tribe_title.data
                    else None
                ),
                tribe_description=(
                    form.tribe_description.data.strip()
                    if form.tribe_description.data
                    else None
                ),
                tribe_button_text=(
                    form.tribe_button_text.data.strip()
                    if form.tribe_button_text.data
                    else None
                ),
            )

            db.session.add(post)

        # Update existing post
        else:

            post.title = form.title.data
            post.content = content_html.strip()
            post.featured_image = featured_image

            post.content_hash = hash_content(
                content_html
            )

            post.tribe_url = (
                form.tribe_url.data.strip()
                if form.tribe_url.data
                else None
            )

            post.tribe_title = (
                form.tribe_title.data.strip()
                if form.tribe_title.data
                else None
            )

            post.tribe_description = (
                form.tribe_description.data.strip()
                if form.tribe_description.data
                else None
            )

            post.tribe_button_text = (
                form.tribe_button_text.data.strip()
                if form.tribe_button_text.data
                else None
            )

            if post.status == "rejected":
                post.resubmission_count = (
                    post.resubmission_count or 0
                ) + 1

                post.status = "draft"
                post.is_published = False

        # Assign category
        category = (
            Category.query
            .options(
                load_only(
                    Category.id,
                    Category.name,
                )
            )
            .filter(
                Category.id == form.category.data
            )
            .first()
        )

        if not category:
            flash(
                "Invalid category selected",
                "danger"
            )
            return redirect(request.url)

        post.category = category

        # Assign selected labels
        selected_label_ids = [
            int(label_id)
            for label_id in (form.labels.data or [])
            if str(label_id).isdigit()
        ]

        post.labels = (
            Label.query
            .options(
                load_only(
                    Label.id,
                    Label.name,
                )
            )
            .filter(
                Label.id.in_(selected_label_ids)
            )
            .all()
            if selected_label_ids
            else []
        )

        # Assign tags
        raw_tags = request.form.get(
            "tags", ""
        )

        post.tags = process_tags(raw_tags)

        if not safe_commit():
            flash(
                "Unable to save the draft. Please try again.",
                "danger"
            )
            return redirect(
                url_for("public.user_dashboard")
            )
  
        old_slug = post.slug if post else None
        old_category_id = post.category_id if post else None
        was_public = bool(
            post
            and post.is_published
            and post.status == "published"
        )

        invalidate_user_dashboard(
            current_user.id
        )
        
        invalidate_admin_dashboard()
        
        if was_public:
        
            invalidate_all_post_caches(
                post_slug=old_slug,
                category_id=old_category_id,
                user_id=current_user.id,
            )
        
        elif post.is_published and post.status == "published":
        
            invalidate_all_post_caches(
                post_slug=post.slug,
                category_id=post.category_id,
                user_id=current_user.id,
            )
  
        clear_public_content_cache()

        flash(
            "Draft saved successfully.",
            "success"
        )

        return redirect(
            url_for("public.user_dashboard")
        )

    return render_template(
        "user/create.html",
        form=form,
        post=post,
        rules=rules
    )

@public_bp.route("/post/draft", methods=["POST"])
@csrf.exempt
@login_required
def save_draft():

    if not require_custom_username():
        return jsonify({
            "status": "username_required",
            "message": (
                "Please visit your profile and choose a unique username "
                "before saving drafts."
            ),
            "redirect_url": url_for(
                "public.user_profile",
                username=current_user.username
            )
        }), 403

    content_html = request.form.get("content", "").strip()

    if not content_html:
        return jsonify({
            "status": "ignored"
        })

    title = (
        request.form.get("title", "").strip()
        or "Untitled Draft"
    )

    featured_image = (
        request.form.get("featured_image", "").strip()
        or None
    )

    category_id = request.form.get("category")
    label_ids = request.form.getlist("labels")
    raw_tags = request.form.get("tags", "")
    post_id = request.form.get("post_id")

    tribe_url = request.form.get("tribe_url", "").strip() or None
    tribe_title = request.form.get("tribe_title", "").strip() or None
    tribe_description = (
        request.form.get("tribe_description", "").strip() or None
    )
    tribe_button_text = (
        request.form.get("tribe_button_text", "").strip() or None
    )

    # --------------------------------------------------
    # 1. VALIDATE AND LOAD EXISTING POST
    # --------------------------------------------------
    try:
        if post_id:

            try:
                post_id = int(post_id)
            except (ValueError, TypeError):
                return jsonify({
                    "status": "not_found"
                }), 404

            post = (
                Post.query
                .options(
                    load_only(
                        Post.id,
                        Post.user_id,
                        Post.slug,
                    )
                )
                .filter(
                    Post.id == post_id,
                    Post.user_id == current_user.id,
                )
                .first()
            )

            if not post:
                return jsonify({
                    "status": "not_found"
                }), 404

            is_new = False

            if not post.slug:
                post.slug = (
                    generate_unique_slug(title)
                    or f"draft-{int(time.time())}"
                )

        else:

            slug = (
                generate_unique_slug(title)
                or f"draft-{int(time.time())}"
            )

            post = Post(
                user_id=current_user.id,
                title=title,
                slug=slug,
                status="draft",
                is_published=False,
                content_hash=hash_content(content_html),
            )

            db.session.add(post)
            is_new = True

        # --------------------------------------------------
        # 2. UPDATE POST FIELDS
        # --------------------------------------------------
        post.title = title
        post.content = content_html
        post.featured_image = featured_image

        post.status = "draft"
        post.is_published = False

        post.content_hash = hash_content(content_html)

        post.tribe_url = tribe_url
        post.tribe_title = tribe_title
        post.tribe_description = tribe_description
        post.tribe_button_text = tribe_button_text

        # --------------------------------------------------
        # 3. EXTRACT FEATURED IMAGE IF MISSING
        # --------------------------------------------------
        if not post.featured_image:

            soup = BeautifulSoup(
                content_html,
                "html.parser"
            )

            first_img = soup.find("img")

            if first_img:
                post.featured_image = first_img.get("src")

        # --------------------------------------------------
        # 4. CATEGORY
        # --------------------------------------------------
        if category_id:

            try:
                category_id = int(category_id)
            except (ValueError, TypeError):
                category_id = None

            if category_id is not None:

                category_exists = (
                    db.session.query(Category.id)
                    .filter(Category.id == category_id)
                    .first()
                )

                if category_exists:
                    post.category_id = category_id

        # --------------------------------------------------
        # 5. LABELS
        # --------------------------------------------------
        valid_label_ids = []

        for label_id in label_ids:
            try:
                valid_label_ids.append(int(label_id))
            except (ValueError, TypeError):
                continue

        post.labels = (
            Label.query
            .filter(Label.id.in_(valid_label_ids))
            .all()
            if valid_label_ids
            else []
        )

        # --------------------------------------------------
        # 6. TAGS
        # --------------------------------------------------
        post.tags = process_tags(raw_tags)

        # --------------------------------------------------
        # 7. SAVE
        # --------------------------------------------------
        # New posts need a flush before their ID is available.
        db.session.flush()

        saved_post_id = post.id

        if not safe_commit():

            db.session.rollback()
        
            current_app.logger.error(
                "Draft save transaction failed for user %s",
                current_user.id,
            )
        
            return jsonify({
                "status": "error",
                "message": "Failed to save draft.",
            }), 500
        
        # Invalidate the author's dashboard.
        invalidate_user_dashboard(current_user.id)
        
        # Draft changes may affect admin dashboard statistics.
        invalidate_admin_dashboard()
        
        # Preserve existing public cache invalidation.
        clear_public_content_cache()

        return jsonify({
            "status": "saved",
            "post_id": saved_post_id,
        })

    except Exception:

        db.session.rollback()

        current_app.logger.exception(
            "Unexpected error while saving draft for user %s",
            current_user.id,
        )

        return jsonify({
            "status": "error",
            "message": "Failed to save draft.",
        }), 500

@public_bp.route(
    "/post/user/<int:id>/submit",
    methods=["POST"]
)
@login_required
def submit_user_post(id):

    if not require_custom_username():
        return redirect(
            url_for(
                "public.user_profile",
                username=current_user.username
            )
        )

    # Fetch the post and category together.
    post = (
        Post.query
        .options(
            load_only(
                Post.id,
                Post.user_id,
                Post.title,
                Post.content,
                Post.category_id,
                Post.status,
                Post.resubmission_count,
                Post.featured_image,
                Post.is_published,
                Post.rejection_reason,
            ),
            joinedload(Post.category).load_only(
                Category.id,
                Category.name,
            )
        )
        .filter(
            Post.id == id,
            Post.user_id == current_user.id,
        )
        .first()
    )

    if not post:
        flash(
            "Post not found or you cannot access it.",
            "danger"
        )

        return redirect(
            url_for("public.user_dashboard")
        )

    # Only drafts and rejected posts can be submitted.
    if post.status not in ("draft", "rejected"):
        flash(
            "This post cannot be submitted.",
            "warning"
        )

        return redirect(
            url_for("public.user_dashboard")
        )

    # Resubmission limit.
    if (
        post.status == "rejected"
        and (post.resubmission_count or 0) >= 2
    ):
        flash(
            "Maximum resubmissions reached.",
            "danger"
        )

        return redirect(
            url_for("public.user_dashboard")
        )

    # Validate content.
    content = post.content or ""

    if not content.strip():
        flash(
            "Post content cannot be empty.",
            "danger"
        )

        return redirect(
            url_for("public.user_dashboard")
        )

    soup = BeautifulSoup(
        content,
        "html.parser"
    )

    text = re.sub(
        r"\s+",
        " ",
        soup.get_text(" ")
    ).strip()

    word_count = len(text.split())

    # Category-specific minimum words.
    category_name = (
        post.category.name.lower()
        if post.category
        else "uncategorized"
    )

    category_rules = CATEGORY_RULES.get(
        category_name,
        {"min_words": 150}
    )

    min_words = category_rules.get(
        "min_words",
        150
    )

    if word_count < min_words:
        flash(
            f"Post content must contain at least "
            f"{min_words} words.",
            "danger"
        )

        return redirect(
            url_for("public.user_dashboard")
        )

    try:

        # Run moderation.
        result = auto_moderate(
            post,
            current_user
        )

        status = result.get(
            "status",
            "pending_review"
        )

        reason = result.get("reason")

        allowed_statuses = {
            "rejected",
            "pending_review",
            "approved",
        }

        if status not in allowed_statuses:
            current_app.logger.warning(
                "Unexpected moderation status '%s' for post %s",
                status,
                post.id,
            )

            status = "pending_review"

            reason = (
                "Post requires manual editorial review."
            )

        post.status = status
        post.rejection_reason = reason
        post.is_published = False

        # Extract featured image if missing.
        if not post.featured_image:

            first_img = soup.find("img")

            if first_img:
                post.featured_image = first_img.get("src")

        # Commit changes.
        if not safe_commit():
            db.session.rollback()
        
            flash(
                "Unable to submit your post. Please try again.",
                "danger"
            )
        
            return redirect(
                url_for("public.user_dashboard")
            )
        
        # Invalidate the author's dashboard.
        invalidate_user_dashboard(current_user.id)
        
        # Update admin dashboard statistics.
        invalidate_admin_dashboard()

        if status == "rejected":

            flash(
                f"Post rejected: {reason}",
                "danger"
            )

        elif status == "pending_review":

            flash(
                "Post submitted for editorial review.",
                "warning"
            )

        elif status == "approved":

            flash(
                "Post approved and awaiting publication.",
                "success"
            )

    except ConnectionError:

        db.session.rollback()

        current_app.logger.exception(
            "Moderation connection failed for post %s",
            id
        )

        flash(
            "Moderation service unavailable. Please try again.",
            "danger"
        )

    except Exception:

        db.session.rollback()

        current_app.logger.exception(
            "Moderation failed for post %s",
            id
        )

        flash(
            "Moderation error. Please try again.",
            "danger"
        )

    return redirect(
        url_for("public.user_dashboard")
    )

@csrf.exempt
@public_bp.route("/upload-image", methods=["POST"])
@login_required
def upload_image_route():
    current_app.logger.info("Upload route hit")
    file = request.files.get("image")
    if not file:
        return jsonify({"error": "No file uploaded"}), 400

    url = upload_image_file(file, folder="SuperiorNews/editor")  # <-- use your helper function
    if not url:
        return jsonify({"error": "Upload failed"}), 500

    return jsonify({"location": url}), 200

@public_bp.route("/post/<int:id>/delete", methods=["POST"])
@login_required
def delete_post(id):

    post = Post.query.get_or_404(id)

    if post.user_id != current_user.id:
        flash(
            "You are not allowed to delete this post.",
            "danger"
        )
        return redirect(url_for("public.user_dashboard"))

    form = DeletePostForm()

    if form.validate_on_submit():

        # Capture information before deleting.
        post_slug = post.slug
        category_id = post.category_id
        user_id = post.user_id

        was_public = (
            post.is_published
            and post.status == "published"
        )

        db.session.delete(post)

        if not safe_commit():
            flash(
                "Failed to delete the post.",
                "danger",
            )
        else:

            invalidate_user_dashboard(user_id)
            invalidate_admin_dashboard()
            clear_public_content_cache()

            if was_public:
                invalidate_all_post_caches(
                    post_slug=post_slug,
                    category_id=category_id,
                    user_id=user_id,
                )

            flash(
                "Post deleted successfully.",
                "success",
            )

    return redirect(url_for("public.user_dashboard"))

@public_bp.route("/login/google")
def google_login():
    client_id = current_app.config["GOOGLE_CLIENT_ID"]
    redirect_uri = current_app.config["REDIRECT_URI"]
    next_page = request.args.get("next", url_for("public.user_dashboard"))

    # Google OAuth URL
    google_auth_url = (
        "https://accounts.google.com/o/oauth2/v2/auth"
        "?response_type=code"
        f"&client_id={client_id}"
        f"&redirect_uri={redirect_uri}"
        f"&state={quote(next_page)}"
        "&scope=openid%20email%20profile"
        "&prompt=select_account"
        "&include_granted_scopes=true" 
    )
    return redirect(google_auth_url)

@public_bp.route("/login/google/callback")
def google_callback():
    client_id = current_app.config["GOOGLE_CLIENT_ID"]
    redirect_uri = current_app.config["REDIRECT_URI"]
    client_secret = current_app.config["CLIENT_SECRET"]
    code = request.args.get("code")
    if not code:
        flash("Google login failed: no code", "error")
        return redirect(url_for("public.user_login"))

    # Exchange code for tokens
    token_url = "https://oauth2.googleapis.com/token"
    data = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code"
    }
    try:
        response = requests.post(
            token_url,
            data=data,
            timeout=15,
        )
        response.raise_for_status()
        token_response = response.json()
    except (requests.RequestException, ValueError):
        current_app.logger.exception(
            "Google OAuth token exchange failed"
        )
        flash(
            "Google could not log you in. Please try again.",
            "error",
        )
        return redirect(url_for("public.user_login"))

    # 🚨 Ensure id_token exists
    id_token_value = token_response.get("id_token")
    if not id_token_value:
        flash("Google could not log you in. Try again", "error")
        return redirect(url_for("public.user_login"))

    # ✅ Verify token
    idinfo = id_token.verify_oauth2_token(
        id_token_value,
        google_requests.Request(),
        client_id,
        clock_skew_in_seconds=5
    )

    # idinfo contains user info
    user_email = (idinfo.get("email") or "").strip().lower()
    user_name = idinfo.get("name") or ""
    oauth_id = idinfo.get("sub")
    
    if not user_email or not oauth_id or not idinfo.get("email_verified"):
        flash("A verified Google email is required.", "danger")
        return redirect(url_for("public.user_login"))

    # Save or get user from DB
    user = User.query.filter((User.email==user_email) | (User.oauth_id == oauth_id)).first()
    if user:
        # Update login info only
        user.last_login = datetime.utcnow()
        user.login_count = (user.login_count or 0) + 1
    else:
        user = User(email=user_email, username=generate_google_username(user_name), oauth_provider="google", oauth_id=oauth_id, is_active=1, email_verified=True, email_verified_at=datetime.now(UTC), created_at=datetime.utcnow(), last_login=datetime.utcnow(),)
        db.session.add(user)
        db.session.flush()

        existing_subscriber = Subscriber.query.filter_by(email=user.email).first()
        if not existing_subscriber:
          subscriber = Subscriber(email=user.email, user_id=user.id, is_active=True)
          db.session.add(subscriber)
        elif not existing_subscriber.is_active:
            existing_subscriber.is_active = True
            db.session.add(existing_subscriber)
        if not safe_commit():
          print("Failed to login user")

    next_page = request.args.get('state', url_for("public.user_dashboard"))

    login_user(user)
    track_login(user)
    flash("Logged in successfully", "success")

    return redirect(url_for("public.user_dashboard"))

@public_bp.route("/auth/google/onetap", methods=["POST"])
def google_one_tap():
    data = request.get_json(silent=True) or {}
    token = data.get("credential")

    if not token:
        return jsonify({
            "success": False,
            "error": "No token provided",
        }), 400

    client_id = current_app.config.get("GOOGLE_CLIENT_ID")

    if not client_id:
        current_app.logger.error(
            "GOOGLE_CLIENT_ID is missing from application configuration"
        )
        return jsonify({
            "success": False,
            "error": "Google login is not configured.",
        }), 500

    try:
        idinfo = id_token.verify_oauth2_token(
            token,
            google_requests.Request(),
            client_id,
        )
    except ValueError:
        return jsonify({
            "success": False,
            "error": "Invalid Google credential.",
        }), 400
    except Exception:
        current_app.logger.exception(
            "Google One Tap verification failed"
        )
        return jsonify({
            "success": False,
            "error": "Google authentication failed.",
        }), 400

    email = (idinfo.get("email") or "").strip().lower()
    oauth_id = idinfo.get("sub")
    name = (idinfo.get("name") or "").strip()
    picture = idinfo.get("picture")

    # Do not accept an unverified Google email.
    if not email or not oauth_id or not idinfo.get("email_verified"):
        return jsonify({
            "success": False,
            "error": "A verified Google email is required.",
        }), 400

    try:
        user = User.query.filter(
            or_(
                User.oauth_id == oauth_id,
                User.email == email,
            )
        ).first()

        if user:
            # Do not silently link a different Google identity
            # to an existing account with the same email.
            if user.oauth_id and user.oauth_id != oauth_id:
                return jsonify({
                    "success": False,
                    "error": (
                        "This email is already associated with "
                        "another login method."
                    ),
                }), 409

            if not user.oauth_id:
                user.oauth_id = oauth_id
                user.oauth_provider = "google"

            if picture and not user.avatar:
                user.avatar = picture
  
            user.email_verified = True

            if not user.email_verified_at:
                user.email_verified_at = datetime.now(UTC)

        else:
            username=generate_google_username(name)

            user = User(
                email=email,
                username=username,
                oauth_provider="google",
                oauth_id=oauth_id,
                avatar=picture,
                email_verified=True,
                email_verified_at=datetime.now(UTC),
            )

            db.session.add(user)

        user.last_login = datetime.now(UTC)
        user.login_count = (user.login_count or 0) + 1

        if not safe_commit():
            return jsonify({
                "success": False,
                "error": "Unable to complete Google login.",
            }), 500

        login_user(user)

        return jsonify({
            "success": True,
            "redirect_url": url_for("public.user_dashboard"),
        })

    except Exception:
        db.session.rollback()

        current_app.logger.exception(
            "Google One Tap account processing failed"
        )

        return jsonify({
            "success": False,
            "error": "Unable to complete Google login.",
        }), 500

@public_bp.route('/logout')
def user_logout():
    logout_user()
    flash("You are logged out", "success")
    return redirect(url_for('public.index'))

@public_bp.route("/")
def index():

    form = SubscribeForm()

    now = datetime.utcnow()

    one_day_ago = now - timedelta(days=1)

    fourteen_days_ago = now - timedelta(days=14)

    six_hours_ago = now - timedelta(hours=6)

    published_filter = (
        Post.is_published.is_(True),
        Post.status == "published",
    )

    # ==================================================
    # HOMEPAGE CONTENT LOADER
    # ==================================================

    def load_homepage_content():

        # ----------------------------------------------
        # 1. LATEST POSTS
        # ----------------------------------------------

        latest_posts = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.slug,
                    Post.featured_image,
                    Post.created_at,
                )
            )
            .filter(
                *published_filter,
                Post.created_at >= one_day_ago,
            )
            .order_by(
                Post.created_at.desc()
            )
            .limit(3)
            .all()
        )

        latest_ids = [
            post.id
            for post in latest_posts
        ]

        # ----------------------------------------------
        # 2. POPULAR POSTS
        # ----------------------------------------------

        eligible_posts = (
            db.session.query(Post.id)
            .filter(
                *published_filter,
                Post.created_at >= one_day_ago,
            )
            .subquery()
        )

        comment_counts = (
            db.session.query(
                Comment.post_id.label("post_id"),
                func.count(
                    Comment.id
                ).label("comment_count"),
            )
            .join(
                eligible_posts,
                eligible_posts.c.id == Comment.post_id,
            )
            .group_by(
                Comment.post_id
            )
            .subquery()
        )

        popularity_score = (
            func.coalesce(Post.views, 0)
            + func.coalesce(Post.like_count, 0)
            + func.coalesce(
                comment_counts.c.comment_count,
                0,
            )
        )

        popular_query = (
            db.session.query(Post)
            .outerjoin(
                comment_counts,
                Post.id == comment_counts.c.post_id,
            )
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.slug,
                    Post.featured_image,
                    Post.created_at,
                    Post.views,
                    Post.like_count,
                )
            )
            .filter(
                *published_filter,
                Post.created_at >= one_day_ago,
            )
        )

        if latest_ids:

            popular_query = popular_query.filter(
                ~Post.id.in_(latest_ids)
            )

        popular_posts = (
            popular_query
            .order_by(
                popularity_score.desc(),
                Post.created_at.desc(),
            )
            .limit(3)
            .all()
        )

        popular_ids = [
            post.id
            for post in popular_posts
        ]

        # ----------------------------------------------
        # 3. OTHER RECENT POSTS
        # ----------------------------------------------

        excluded_ids = latest_ids + popular_ids

        posts_query = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.slug,
                    Post.featured_image,
                    Post.created_at,
                    Post.read_time,
                    Post.user_id,
                ),

                joinedload(
                    Post.author
                ).load_only(
                    User.id,
                    User.username,
                ),

                selectinload(
                    Post.labels
                ).load_only(
                    Label.id,
                    Label.name,
                ),

                selectinload(
                    Post.tags
                ).load_only(
                    Tag.id,
                    Tag.name,
                    Tag.slug,
                ),
            )
            .filter(
                *published_filter,
                Post.created_at >= fourteen_days_ago,
            )
        )

        if excluded_ids:

            posts_query = posts_query.filter(
                ~Post.id.in_(excluded_ids)
            )

        posts = (
            posts_query
            .order_by(
                Post.created_at.desc()
            )
            .limit(50)
            .all()
        )

        # ----------------------------------------------
        # 4. CATEGORY SECTIONS
        # ----------------------------------------------

        categories = (
            Category.query
            .options(
                load_only(
                    Category.id,
                    Category.name,
                    Category.slug,
                )
            )
            .order_by(
                Category.name
            )
            .all()
        )

        ranked_posts = (
            db.session.query(
                Post.id.label("post_id"),
                Post.category_id.label("category_id"),

                func.row_number()
                .over(
                    partition_by=Post.category_id,
                    order_by=Post.created_at.desc(),
                )
                .label("row_number"),
            )
            .filter(
                *published_filter,
                Post.created_at >= one_day_ago,
                Post.category_id.isnot(None),
            )
            .subquery()
        )

        recent_category_posts = (
            Post.query
            .join(
                ranked_posts,
                ranked_posts.c.post_id == Post.id,
            )
            .options(
                load_only(
                    Post.id,
                    Post.category_id,
                    Post.title,
                    Post.slug,
                    Post.featured_image,
                    Post.created_at,
                )
            )
            .filter(
                ranked_posts.c.row_number <= 3
            )
            .order_by(
                Post.category_id,
                Post.created_at.desc(),
            )
            .all()
        )

        grouped = defaultdict(list)

        for post in recent_category_posts:

            grouped[post.category_id].append(post)

        today_categories = []

        for category in categories:

            category_posts = grouped.get(
                category.id,
                [],
            )

            if category_posts:

                today_categories.append({
                    "category": category,
                    "posts": category_posts,
                })

        # ----------------------------------------------
        # 5. POPULAR TAGS
        # ----------------------------------------------

        popular_tag_rows = (
            db.session.query(
                Tag,
                func.count(
                    Post.id
                ).label("post_count"),
            )
            .join(
                post_tags,
                post_tags.c.tag_id == Tag.id,
            )
            .join(
                Post,
                Post.id == post_tags.c.post_id,
            )
            .options(
                load_only(
                    Tag.id,
                    Tag.name,
                    Tag.slug,
                )
            )
            .filter(
                *published_filter,
            )
            .group_by(
                Tag.id
            )
            .order_by(
                func.count(Post.id).desc(),
                Tag.id.asc(),
            )
            .limit(10)
            .all()
        )

        popular_tags = [
            tag
            for tag, post_count in popular_tag_rows
        ]

        return {
            "latest_posts": latest_posts,
            "popular_posts": popular_posts,
            "posts": posts,
            "today_categories": today_categories,
            "popular_tags": popular_tags,
        }

    # ==================================================
    # RETRIEVE CACHED HOMEPAGE CONTENT
    # ==================================================

    homepage_data = get_cached_value(
        versioned_cache_key(
            "homepage",
            "content",
        ),
        timeout=86400,
        loader=load_homepage_content,
    )

    latest_posts = homepage_data["latest_posts"]

    popular_posts = homepage_data["popular_posts"]

    posts = homepage_data["posts"]

    today_categories = homepage_data["today_categories"]

    popular_tags = homepage_data["popular_tags"]

    # ==================================================
    # 6. BREAKING NEWS
    # Separate five-minute cache.
    # ==================================================

    def load_breaking_posts():

        return (
            Post.query
            .join(Post.labels)
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.slug,
                )
            )
            .filter(
                Label.name.ilike("%breaking%"),
                *published_filter,
                Post.published_at >= six_hours_ago,
            )
            .order_by(
                Post.published_at.desc()
            )
            .limit(5)
            .all()
        )

    breaking_posts = get_cached_value(
        versioned_cache_key(
            "global_navigation",
            "breaking_posts",
        ),
        timeout=300,
        loader=load_breaking_posts,
    )

    # ==================================================
    # 7. SUPERIOR ADS
    # Always retrieve outside cache.
    # ==================================================

    homepage_banner_ad = get_superior_ad(
        placement="homepage_banner",
    )

    sidebar_ad = get_superior_ad(
        placement="sidebar",
    )

    homepage_banner_context = None

    sidebar_context = None

    if homepage_banner_ad:

        homepage_banner_context = make_ad_tracking_context(
            homepage_banner_ad,
            publisher="superior-news",
            placement="homepage_banner",
        )

    if sidebar_ad:

        sidebar_context = make_ad_tracking_context(
            sidebar_ad,
            publisher="superior-news",
            placement="sidebar",
        )

    # ==================================================
    # 8. RENDER
    # ==================================================

    return render_template(
        "homepage.html",
        posts=posts,
        popular_posts=popular_posts,
        popular_tags=popular_tags,
        latest_posts=latest_posts,
        category_sections=today_categories,
        homepage_banner_ad=homepage_banner_ad,
        sidebar_ad=sidebar_ad,
        homepage_banner_context=homepage_banner_context,
        sidebar_context=sidebar_context,
        breaking_posts=breaking_posts,
        Post=Post,
        form=form,
    )

@public_bp.route(
    "/post/<slug>",
    endpoint="post_detail",
)
def post_detail(slug):

    # ==================================================
    # 1. VALIDATE SLUG
    # ==================================================

    if not slug or slug.lower() in {
        "none",
        "null",
        "undefined",
    }:

        current_app.logger.warning(
            "Invalid article slug requested: %r",
            slug,
        )

        abort(404)

    now = datetime.utcnow()

    two_days_ago = now - timedelta(days=2)

    form = SubscribeForm()

    # ==================================================
    # 2. CACHE MAIN ARTICLE
    # Comments are deliberately excluded.
    # ==================================================

    def load_article():

        article = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.slug,
                    Post.content,
                    Post.user_id,
                    Post.category_id,
                    Post.views,
                    Post.like_count,
                    Post.featured_image,
                    Post.created_at,
                    Post.tribe_url,
                    Post.tribe_title,
                    Post.tribe_description,
                    Post.tribe_button_text,
                ),

                joinedload(
                    Post.author
                ).load_only(
                    User.id,
                    User.username,
                ),

                joinedload(
                    Post.category
                ).load_only(
                    Category.id,
                    Category.name,
                ),

                selectinload(
                    Post.tags
                ).load_only(
                    Tag.id,
                    Tag.name,
                ),
            )
            .filter(
                Post.slug == slug,
                Post.is_published.is_(True),
                Post.status == "published",
            )
            .first_or_404()
        )
  
        return {
            "post": article,
            "likes_count": article.like_count or 0,
        }

    article_data = get_cached_value(
        versioned_cache_key("post", slug),
        timeout=86400,
        loader=load_article,
    )

    post = article_data["post"]
    likes_count = article_data["likes_count"]

    # ==================================================
    # 3. BATCHED VIEW TRACKING
    # ==================================================
    
    from app.utils.view_counter import (
        record_article_view,
        get_pending_views,
    )
    
    session_id = session.get("session_id")
    
    if not session_id:
    
        session_id = str(uuid.uuid4())
        session["session_id"] = session_id
    
    try:
    
        record_article_view(
            session_id=session_id,
            post_id=post.id,
        )
    
    except Exception:
    
        # Redis is unavailable.
        # Preserve the old database tracking as a fallback.
    
        current_app.logger.exception(
            "Using database fallback for article view."
        )
    
        view_cutoff = datetime.now(UTC) - timedelta(hours=24)
    
        already_viewed = (
            db.session.query(PageView.id)
            .filter(
                PageView.path == f"/post/{slug}",
                PageView.session_id == session_id,
                PageView.created_at >= view_cutoff,
            )
            .first()
        )
    
        if not already_viewed:
    
            db.session.add(
                PageView(
                    user_id=getattr(current_user, "id", None),
                    session_id=session_id,
                    path=f"/post/{slug}",
                    ip_address=request.remote_addr,
                    created_at=datetime.now(UTC),
                )
            )
    
            db.session.query(Post).filter(
                Post.id == post.id
            ).update(
                {
                    Post.views: (
                        db.func.coalesce(Post.views, 0) + 1
                    )
                },
                synchronize_session=False,
            )
    
            if safe_commit():
              cache.delete(f"post_views:{post.id}")
    
    
    # ==================================================
    # 4. DISPLAY VIEW COUNT
    # ==================================================
    
    def load_post_views():
    
        return (
            db.session.query(Post.views)
            .filter(Post.id == post.id)
            .scalar()
            or 0
        )
    
    
    base_views = get_cached_value(
        f"post_views:{post.id}",
        timeout=60 * 60 * 2,
        loader=load_post_views,
    )
    
    pending_views = get_pending_views(post.id)
    
    post.views = base_views + pending_views

    # ==================================================
    # 4. COMMENTS AND REPLIES
    # NEVER CACHE THESE.
    # ==================================================

    comments = (
        Comment.query
        .options(
            load_only(
                Comment.id,
                Comment.post_id,
                Comment.user_id,
                Comment.content,
                Comment.created_at,
            ),

            joinedload(
                Comment.user
            ).load_only(
                User.id,
                User.username,
            ),

            selectinload(
                Comment.replies
            ).options(

                load_only(
                    Reply.id,
                    Reply.user_id,
                    Reply.comment_id,
                    Reply.content,
                    Reply.created_at,
                ),

                joinedload(
                    Reply.user
                ).load_only(
                    User.id,
                    User.username,
                ),
            ),
        )
        .filter(
            Comment.post_id == post.id,
        )
        .order_by(
            Comment.created_at.desc()
        )
        .all()
    )

    # ==================================================
    # 5. RELATED STORIES
    # Separate cache from the main article.
    # ==================================================

    def load_related_posts():

        return (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.title,
                    Post.slug,
                    Post.featured_image,
                    Post.created_at,
                    Post.views,
                )
            )
            .filter(
                Post.is_published.is_(True),
                Post.status == "published",
                Post.category_id == post.category_id,
                Post.id != post.id,
                Post.published_at >= two_days_ago,
                Post.slug.isnot(None),
                Post.slug != "",
            )
            .order_by(
                desc(
                    func.coalesce(
                        Post.views,
                        0,
                    )
                    + func.coalesce(
                        Post.like_count,
                        0,
                    )
                    + func.coalesce(
                        Post.related_clicks,
                        0,
                    )
                )
            )
            .limit(5)
            .all()
        )

    related_posts = get_cached_value(
        versioned_cache_key(
            "post",
            slug,
            "related",
        ),
        timeout=86400,
        loader=load_related_posts,
    )

    # ==================================================
    # 6. RELATED SECTION TITLE
    # ==================================================

    if (
        related_posts
        and (related_posts[0].views or 0) >= 1000
    ):

        section_title = "Trending in This Category"

    else:

        section_title = "Related Stories"

    # ==================================================
    # 7. ARTICLE CONTENT
    # ==================================================

    content_html = inject_inpost_content(
        post.content,
        category=(
            post.category.name
            if post.category
            else None
        ),
    )

    # ==================================================
    # 8. RENDER
    # ==================================================

    return render_template(
        "post.html",
        post=post,
        comments=comments,
        likes_count=likes_count,
        content_html=content_html,
        related_posts=related_posts,
        form=form,
        section_title=section_title,
    )

@public_bp.route("/track-related-click", methods=["POST"])
def track_related_click():
    data = request.get_json()
    post = Post.query.get(data["post_id"])
    if post:
        post.related_clicks = (post.related_clicks or 0) + 1
        if not safe_commit():
          print("Failed to view related posts")
    return {"status": "ok"}

# Add comment
@public_bp.route('/comment/<slug>', methods=['POST'])
@login_required
def add_comment(slug):
    post = Post.query.filter_by(slug=slug).first_or_404()
    content = request.form['content']
    comment = Comment(content=content, user_id=current_user.id, post_id=post.id)
    db.session.add(comment)
    if safe_commit():

        invalidate_homepage_cache()
    
        flash(
            "Comment submitted successfully.",
            "success",
        )

    # Check if AJAX request
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "username": current_user.username,
            "content": content,
            "created_at": comment.created_at.strftime('%b %d, %Y %H:%M'),
            "reply_url": url_for("public.add_reply", comment_id=comment.id),
            "csrf_token": (generate_csrf() if "generate_csrf" in globals() else "")
        })
    flash("Comment posted!", "success")
    return redirect(url_for('public.post_detail', slug=slug))

# Add reply
@public_bp.route('/reply/<int:comment_id>', methods=['POST'])
@login_required
def add_reply(comment_id):
    comment = Comment.query.get_or_404(comment_id)
    content = request.form['content']
    reply = Reply(content=content, user_id=current_user.id, comment_id=comment.id)
    db.session.add(reply)
    if safe_commit():

        invalidate_homepage_cache()
    
        flash(
            "Reply submitted successfully.",
            "success",
        )
    return jsonify({
        "username": current_user.username,
        "content": reply.content,
        "created_at": reply.created_at.strftime("%b %d, %Y %H:%M")
    })

@public_bp.route("/search")
def search():
    query = request.args.get("q", "").strip()[:150]

    page = max(request.args.get("page", 1, type=int), 1)

    results = None

    if query:
        search_filter = or_(
            Post.title.ilike(f"%{query}%"),
            Post.content.ilike(f"%{query}%"),
        )

        results = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.slug,
                    Post.title,
                    Post.featured_image,
                    Post.created_at,
                    Post.read_time,
                    Post.category_id,
                ),
                joinedload(Post.category).load_only(
                    Category.id,
                    Category.slug,
                    Category.name,
                ),
            )
            .filter(
                Post.is_published.is_(True),
                Post.status == "published",
                search_filter,
            )
            .order_by(Post.created_at.desc())
            .paginate(
                page=page,
                per_page=15,
                error_out=False,
            )
        )

    return render_template(
        "search.html",
        query=query,
        results=results,
    )

@public_bp.route("/load-more")
def load_more():
    page = max(
        request.args.get("page", 1, type=int),
        1,
    )

    pagination = (
        Post.query
        .filter(
            Post.is_published.is_(True),
            Post.status == "published",
        )
        .order_by(Post.created_at.desc())
        .paginate(
            page=page,
            per_page=5,
            error_out=False,
        )
    )

    if not pagination.items:
        return jsonify({
            "html": "",
            "has_more": False,
        })

    html = render_template(
        "post_cards.html",
        posts=pagination.items,
    )

    return jsonify({
        "html": html,
        "has_more": pagination.has_next,
    })

@public_bp.route("/pricing", endpoint="pricing")
def pricing_page():
    return render_template("pricing.html")

@public_bp.route("/subscribe", methods=["POST"])
def subscribe():
    form = SubscribeForm()

    if not form.validate_on_submit():
        flash("Invalid email submission.", "error")
        return redirect(request.referrer)

    email = form.email.data.lower().strip()

    if not email:
        flash("Please enter an email address.", "error")
        return redirect(request.referrer)

    existing = Subscriber.query.filter_by(email=email).first()

    if existing:
        if not existing.is_active:
            existing.is_active = True
            db.session.commit()
        flash("You're already subscribed", "info")
        return redirect(request.referrer)

    token = secrets.token_urlsafe(32)

    subscriber = Subscriber(
        email=email,
        unsubscribe_token=token, 
        is_active=True
    )

    db.session.add(subscriber)
    if not safe_commit():
        print("Failed to add subscribers")
        flash("Something went wrong. Try again.", "error")
        return redirect(request.referrer)

    # ✅ SEND WELCOME EMAIL HERE
    send_welcome_email(email, token)

    flash("Thanks for subscribing", "success")
    return redirect(request.referrer)

@public_bp.route("/unsubscribe/<token>")
def unsubscribe(token):
    subscriber = Subscriber.query.filter_by(
        unsubscribe_token=token
    ).first_or_404()

    subscriber.is_active = False

    if not safe_commit():
        current_app.logger.error(
            "Failed to unsubscribe %s",
            subscriber.email,
        )

        return (
            "Error unsubscribing. Please try again.",
            500,
        )

    flash(
        f"You have been unsubscribed successfully. {subscriber.email}",
        "success",
    )

    return redirect(url_for("public.index"))

@public_bp.route(
    "/internal/cron/flush-views",
    methods=["GET"],
)
def cron_flush_views():

    cron_secret = os.getenv("VIEW_CRON_SECRET")

    # Never allow execution without a configured secret.
    if not cron_secret:
        current_app.logger.error(
            "VIEW_CRON_SECRET is not configured."
        )

        return jsonify({
            "status": "error",
            "message": "Cron service is not configured.",
        }), 503

    supplied_secret = request.args.get("key", "")

    if not hmac.compare_digest(
        supplied_secret,
        cron_secret,
    ):

        return jsonify({
            "status": "error",
            "message": "Unauthorized.",
        }), 403

    try:

        from app.jobs.flush_views import flush_views

        result = flush_views()

        return jsonify(result), 200

    except Exception:

        current_app.logger.exception(
            "Article view cron execution failed."
        )

        return jsonify({
            "status": "error",
            "message": "View processing failed.",
        }), 500

@public_bp.route("/tag/<string:slug>")
def tag(slug):
    tag = Tag.query.filter_by(
        slug=slug
    ).first_or_404()

    page = max(
        request.args.get("page", 1, type=int),
        1,
    )

    posts = (
        Post.query
        .filter(
            Post.tags.any(Tag.id == tag.id),
            Post.is_published.is_(True),
            Post.status == "published",
        )
        .order_by(
            Post.created_at.desc(),
            Post.id.desc(),
        )
        .paginate(
            page=page,
            per_page=15,
            error_out=False,
        )
    )

    return render_template(
        "tag.html",
        tag=tag,
        posts=posts,
    )

@public_bp.route("/category/<string:slug>")
def category(slug):
    form = SubscribeForm()

    category = (
        Category.query
        .filter_by(slug=slug)
        .first_or_404()
    )

    page = max(
        request.args.get("page", 1, type=int),
        1,
    )

    # --------------------------------------------------
    # 1. CATEGORY ARTICLE PAGINATION
    # --------------------------------------------------
    
    def load_category_posts():
    
        pagination = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.slug,
                    Post.title,
                    Post.category_id,
                    Post.user_id,
                    Post.featured_image,
                    Post.created_at,
                    Post.read_time,
                ),
                joinedload(Post.author).load_only(
                    User.id,
                    User.username,
                ),
                selectinload(Post.tags).load_only(
                    Tag.id,
                    Tag.name,
                    Tag.slug,
                ),
                selectinload(Post.labels).load_only(
                    Label.id,
                    Label.name,
                ),
            )
            .filter(
                Post.category_id == category.id,
                Post.is_published.is_(True),
                Post.status == "published",
            )
            .order_by(Post.created_at.desc())
            .paginate(
                page=page,
                per_page=15,
                error_out=False,
            )
        )
    
        return {
            "items": pagination.items,
            "total": pagination.total,
        }
  
    category_data = get_cached_value(
        versioned_cache_key(
            "category",
            category.id,
            page,
        ),
        timeout=86400,
        loader=load_category_posts,
    )

    posts = CachedPagination(
        items=category_data["items"],
        page=page,
        per_page=15,
        total=category_data["total"],
    )

    # --------------------------------------------------
    # 2. SUPERIOR ADS
    # --------------------------------------------------
    homepage_banner_ad = get_superior_ad(
        placement="homepage_banner",
    )

    sidebar_ad = get_superior_ad(
        placement="sidebar",
    )

    homepage_banner_context = (
        make_ad_tracking_context(
            homepage_banner_ad,
            publisher="superior-news",
            placement="homepage_banner",
        )
        if homepage_banner_ad
        else None
    )

    sidebar_context = (
        make_ad_tracking_context(
            sidebar_ad,
            publisher="superior-news",
            placement="sidebar",
        )
        if sidebar_ad
        else None
    )

    # --------------------------------------------------
    # 3. TRENDING POST IDS
    # --------------------------------------------------
    def load_trending_post_ids():
        comment_counts = (
            db.session.query(
                Comment.post_id.label("post_id"),
                func.count(Comment.id).label("comment_count"),
            )
            .join(
                Post,
                Post.id == Comment.post_id,
            )
            .filter(
                Post.category_id == category.id,
                Post.is_published.is_(True),
                Post.status == "published",
            )
            .group_by(Comment.post_id)
            .having(func.count(Comment.id) >= 5)
            .subquery()
        )

        popularity_score = (
            func.coalesce(Post.views, 0)
            + func.coalesce(Post.like_count, 0)
            + func.coalesce(comment_counts.c.comment_count, 0)
        )

        rows = (
            db.session.query(Post.id)
            .join(
                comment_counts,
                comment_counts.c.post_id == Post.id,
            )
            .filter(
                Post.category_id == category.id,
                Post.is_published.is_(True),
                Post.status == "published",
            )
            .order_by(
                popularity_score.desc(),
                Post.created_at.desc(),
            )
            .limit(5)
            .all()
        )

        return [row[0] for row in rows]

    trending_cache_key = (
        f"public_category_trending_ids_{category.id}"
    )

    trending_ids = get_cached_value(
        trending_cache_key,
        timeout=86400,
        loader=load_trending_post_ids,
    )

    # --------------------------------------------------
    # 4. LOAD ONLY TRENDING POST FIELDS
    # --------------------------------------------------
    trending_posts = []

    if trending_ids:
        trending_records = (
            Post.query
            .options(
                load_only(
                    Post.id,
                    Post.slug,
                    Post.title,
                    Post.featured_image,
                )
            )
            .filter(
                Post.id.in_(trending_ids),
                Post.category_id == category.id,
                Post.is_published.is_(True),
                Post.status == "published",
            )
            .all()
        )

        trending_by_id = {
            post.id: post
            for post in trending_records
        }

        # Preserve the cached popularity ranking.
        trending_posts = [
            trending_by_id[post_id]
            for post_id in trending_ids
            if post_id in trending_by_id
        ]

        # Get comment counts without loading comment records.
        comment_count_rows = (
            db.session.query(
                Comment.post_id,
                func.count(Comment.id).label("comment_count"),
            )
            .filter(
                Comment.post_id.in_(trending_ids)
            )
            .group_by(Comment.post_id)
            .all()
        )

        comment_counts_by_post = {
            row.post_id: row.comment_count
            for row in comment_count_rows
        }

        for post in trending_posts:
            post.comment_count = comment_counts_by_post.get(
                post.id,
                0,
            )

    # --------------------------------------------------
    # 5. CATEGORY VIEW COUNT
    # --------------------------------------------------
    category.views = (category.views or 0) + 1

    if not safe_commit():
        current_app.logger.warning(
            "Failed to increment category views for category %s",
            category.id,
        )

    # --------------------------------------------------
    # 6. RENDER CATEGORY PAGE
    # --------------------------------------------------
    return render_template(
        "category.html",
        category=category,
        posts=posts,
        form=form,
        homepage_banner_ad=homepage_banner_ad,
        sidebar_ad=sidebar_ad,
        homepage_banner_context=homepage_banner_context,
        sidebar_context=sidebar_context,
        trending_posts=trending_posts,
    )

@public_bp.route("/post/<int:id>/like", methods=["POST"])
@csrf.exempt
def like_post(id):

    # Only retrieve the ID to verify that the post exists.
    post_exists = (
        db.session.query(Post.id)
        .filter(Post.id == id)
        .first()
    )

    if not post_exists:
        return jsonify({
            "error": "Post not found"
        }), 404

    if "sid" not in session:
        session["sid"] = os.urandom(16).hex()

    session_id = session["sid"]

    # Check whether this session has already liked the post.
    existing = (
        db.session.query(Like.id)
        .filter(
            Like.post_id == id,
            Like.session_id == session_id,
        )
        .first()
    )

    if existing:

        count = (
            db.session.query(func.count(Like.id))
            .filter(Like.post_id == id)
            .scalar()
        )

        return jsonify({
            "liked": False,
            "count": count,
        })

    try:

        like = Like(
            post_id=id,
            session_id=session_id,
        )

        db.session.add(like)
        db.session.commit()

        count = (
            db.session.query(func.count(Like.id))
            .filter(Like.post_id == id)
            .scalar()
        )

        return jsonify({
            "liked": True,
            "count": count,
        })

    except Exception:

        db.session.rollback()

        current_app.logger.exception(
            "Failed to like post %s",
            id,
        )

        return jsonify({
            "error": "Unable to process like."
        }), 500

# ----- CONTACT US -----
@public_bp.route("/contact", methods=["GET", "POST"])
@csrf.exempt
def contact():
    if request.method == "POST":
        msg = ContactMessage(
            name=request.form.get("name", "Anonymous"),
            email=request.form.get("email", "anonymous@superiornews.app"),
            subject=request.form.get("subject", "Feedback"),
            message=request.form.get("message", ""),
            type=request.form.get("type", "feedback")  # contact | feedback | report
        )

        db.session.add(msg)
        success = safe_commit()

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"success": True})
  
        if success:
            flash("Your message has been sent successfully.", "success")
        else:
            flash("Failed to send message. Please try again.", "error")
        return redirect(url_for("public.contact"))

    return render_template("contact.html")

@public_bp.route("/contact_feedback", methods=["GET", "POST"])
@csrf.exempt
def contact_feedback():
    if request.method == "POST":
        content = request.form.get("message", "").strip()

        if not content:
            flash("Feedback cannot be empty.", "error")
            return redirect(url_for("public.index"))
    
        if len(content) < 10:
            flash("Feedback must be at least 10 characters.", "error")
            return redirect(url_for("public.index"))
    
        if len(content) > 1000:
            flash("Feedback is too long.", "error")
            return redirect(url_for("public.index"))
        msg = ContactMessage(
            name=request.form.get("name", "Anonymous"),
            email=request.form.get("email", "anonymous@superiornews.app"),
            subject=request.form.get("subject", "Feedback"),
            message=content,
            type=request.form.get("type", "feedback")
        )

        db.session.add(msg)
        success = safe_commit()

        if success:
            flash("Thank you! Your feedback has been submitted.", "success")
        else:
            flash("Failed to send feedback. Please try again.", "error")

        return redirect(url_for("public.index"))

    return render_template("contact.html")

# ----- ABOUT -----
@public_bp.route("/about")
def about():
    settings = AppSettings.query.first()
    return render_template("about.html", settings=settings)

@public_bp.route("/disclaimer")
def disclaimer():
    return render_template("user/disclaimer.html")

# ----- PRIVACY -----
@public_bp.route("/privacy")
def privacy():
    settings = AppSettings.query.first()
    return render_template("privacy.html", settings=settings)

@public_bp.route("/terms")
def terms():
    settings = AppSettings.query.first()
    return render_template("terms.html", settings=settings)

def safe_date(dt):
    if not dt:
        return datetime.utcnow()
    if isinstance(dt, str):
        return datetime.fromisoformat(dt)
    return dt

def safe_date(dt):
    if not dt:
        return datetime.utcnow()

    if isinstance(dt, str):
        try:
            return datetime.fromisoformat(dt)
        except ValueError:
            return datetime.utcnow()

    return dt


@public_bp.route("/sitemap.xml")
@cache.cached(timeout=3600)
def sitemap():
    pages = []

    pages.append({
        "loc": url_for(
            "public.index",
            _external=True,
        ),
        "lastmod": datetime.utcnow(),
    })

    categories = Category.query.order_by(Category.id).all()

    for category in categories:
        pages.append({
            "loc": url_for(
                "public.category",
                slug=category.slug,
                _external=True,
            ),
            "lastmod": datetime.utcnow(),
        })

    posts = (
        Post.query
        .filter(
            Post.is_published.is_(True),
            Post.status == "published",
        )
        .order_by(Post.created_at.desc())
        .limit(45000)
        .all()
    )

    for post in posts:
        pages.append({
            "loc": url_for(
                "public.post_detail",
                slug=post.slug,
                _external=True,
            ),
            "lastmod": safe_date(
                post.updated_at or post.created_at
            ),
            "title": post.title,
        })

    response = make_response(
        render_template(
            "sitemap.xml",
            pages=pages,
        ),
        200,
    )

    response.headers["Content-Type"] = "application/xml; charset=utf-8"

    return response