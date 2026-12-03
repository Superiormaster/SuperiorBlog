from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db


def safe_commit():
    try:
        db.session.commit()
        return True

    except SQLAlchemyError:
        current_app.logger.exception(
            "Database transaction failed during commit."
        )

        db.session.rollback()
        return False