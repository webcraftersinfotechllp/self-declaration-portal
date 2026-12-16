from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


class User(UserMixin, db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='admin')
    is_active_user = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def is_active(self):
        return self.is_active_user

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class State(db.Model):
    __tablename__ = 'states'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    code = db.Column(db.String(10), unique=True, nullable=False)
    departments = db.relationship('Department', backref='state', lazy=True, cascade='all, delete-orphan')
    forms = db.relationship('FormTemplate', backref='state', lazy=True)


class Department(db.Model):
    __tablename__ = 'departments'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    state_id = db.Column(db.Integer, db.ForeignKey('states.id'), nullable=False)
    forms = db.relationship('FormTemplate', backref='department', lazy=True)


class FormTemplate(db.Model):
    __tablename__ = 'form_templates'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(220), unique=True, nullable=False)
    language = db.Column(db.String(30), nullable=False, default='Marathi')

    state_id = db.Column(db.Integer, db.ForeignKey('states.id'), nullable=False)
    department_id = db.Column(db.Integer, db.ForeignKey('departments.id'), nullable=False)

    context_info = db.Column(db.Text, nullable=True)
    process_steps = db.Column(db.Text, nullable=True)
    required_docs = db.Column(db.Text, nullable=True)

    blank_pdf_filename = db.Column(db.String(255), nullable=False)
    docx_template_filename = db.Column(db.String(255), nullable=True)
    fields_json = db.Column(db.Text, default='[]')

    status = db.Column(db.String(30), default='pending')
    download_count = db.Column(db.Integer, default=0)

    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
