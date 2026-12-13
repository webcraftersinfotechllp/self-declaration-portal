import os
import smtplib
import unicodedata
from email.message import EmailMessage
from functools import wraps
from flask import Flask, render_template, redirect, url_for, request, flash, abort
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from models import db, User, State, Department, FormTemplate
from sqlalchemy import func, or_
import os
import io
import re
import html
import uuid
from functools import wraps
from flask import Flask, render_template, redirect, url_for, request, flash, abort, jsonify
from werkzeug.utils import secure_filename
import json
import pymupdf # PyMuPDF
from flask import Flask, render_template, redirect, url_for, request, flash, abort, jsonify, send_file
from dotenv import load_dotenv


load_dotenv()

CONTACT_EMAIL_RE = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)

app = Flask(__name__)
app.config['SECRET_KEY'] = 'swayamghoshna-secret-key-change-in-prod'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///swayamghoshna.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

UPLOAD_FOLDER = os.path.join('static', 'uploads', 'blank_pdfs')
TEMP_MEDIA_FOLDER = os.path.join('static', 'uploads', 'temp_media')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(TEMP_MEDIA_FOLDER, exist_ok=True)

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['TEMP_MEDIA_FOLDER'] = TEMP_MEDIA_FOLDER

db.init_app(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def super_admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != 'super_admin':
            abort(403)
        return f(*args, **kwargs)
    return decorated_function


def seed_initial_data():
    if not User.query.filter_by(role='super_admin').first():
        super_admin = User(
            name='Super Admin',
            email='admin@swayamghoshna.in',
            role='super_admin',
            is_active_user=True
        )
        super_admin.set_password('Admin@123')
        db.session.add(super_admin)

    if not State.query.filter_by(code='MH').first():
        mh = State(name='Maharashtra', code='MH')
        db.session.add(mh)
        db.session.flush()

        default_depts = ['Revenue', 'Agriculture', 'Social Justice', 'Education', 'Rural Development']
        for d_name in default_depts:
            db.session.add(Department(name=d_name, state_id=mh.id))

    db.session.commit()


@app.route('/')
def index():
    state_id = request.args.get('state_id', type=int)
    dept_id = request.args.get('dept_id', type=int)
    language = request.args.get('language', '').strip()
    q = request.args.get('q', '').strip()

    query = FormTemplate.query.filter_by(status='verified')

    if state_id:
        query = query.filter_by(state_id=state_id)
    if dept_id:
        query = query.filter_by(department_id=dept_id)
    if language:
        query = query.filter_by(language=language)
    if q:
        query = query.outerjoin(State).outerjoin(Department).filter(
            or_(
                FormTemplate.title.ilike(f'%{q}%'),
                FormTemplate.context_info.ilike(f'%{q}%'),
                State.name.ilike(f'%{q}%'),
                Department.name.ilike(f'%{q}%')
            )
        )

    forms = query.order_by(FormTemplate.created_at.desc()).all()
    states = State.query.order_by(State.name.asc()).all()
    departments = (
        Department.query.filter_by(state_id=state_id).order_by(Department.name.asc()).all()
        if state_id else
        Department.query.order_by(Department.name.asc()).all()
    )
    languages = [
        language
        for (language,) in (
            db.session.query(FormTemplate.language)
            .filter(
                FormTemplate.status == 'verified',
                FormTemplate.language.isnot(None),
                func.trim(FormTemplate.language) != ''
            )
            .distinct()
            .order_by(FormTemplate.language.asc())
            .all()
        )
    ]
    states_with_counts = (
        db.session.query(State, func.count(FormTemplate.id))
        .outerjoin(
            FormTemplate,
            (FormTemplate.state_id == State.id) & (FormTemplate.status == 'verified')
        )
        .group_by(State.id)
        .order_by(State.name.asc())
        .all()
    )
    departments_with_counts = (
        db.session.query(Department, func.count(FormTemplate.id))
        .outerjoin(
            FormTemplate,
            (FormTemplate.department_id == Department.id) & (FormTemplate.status == 'verified')
        )
        .group_by(Department.id)
        .order_by(Department.name.asc())
        .all()
    )
    total_verified_count = FormTemplate.query.filter_by(status='verified').count()

    return render_template(
        'public/index.html',
        forms=forms,
        states=states,
        departments=departments,
        languages=languages,
        states_with_counts=states_with_counts,
        departments_with_counts=departments_with_counts,
        total_verified_count=total_verified_count,
        selected_state=state_id,
        selected_dept=dept_id,
        selected_lang=language,
        selected_language=language,
        q=q,
        search_q=q
    )

@app.route('/admin/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('admin_dashboard'))

    if request.method == 'POST':
        selected_role = request.form.get('role', 'admin')
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        user = User.query.filter_by(email=email, role=selected_role).first()
        if user and user.check_password(password):
            if not user.is_active_user:
                flash('Your account has been deactivated. Please contact the Super Admin.', 'danger')
                return redirect(url_for('login'))
            login_user(user)
            return redirect(url_for('admin_dashboard'))

        flash('Invalid role, email, or password.', 'danger')

    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/about')
def about():
    total_forms = FormTemplate.query.filter_by(status='verified').count()
    total_states = State.query.count()
    return render_template(
        'public/about.html',
        total_forms=total_forms,
        total_states=total_states
    )

@app.route('/contact', methods=['GET', 'POST'])
def contact():
    submitted = request.args.get('submitted') == '1'
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        subject = request.form.get('subject', '').strip()
        message = request.form.get('message', '').strip()
        valid_name = (
            1 <= len(name) <= 80
            and any(char.isalpha() for char in name)
            and all(
                char.isalpha()
                or unicodedata.category(char).startswith('M')
                or char in " .'-"
                for char in name
            )
        )
        valid_email = (
            len(email) <= 254
            and CONTACT_EMAIL_RE.fullmatch(email) is not None
        )
        valid_subject = (
            1 <= len(subject) <= 120
            and '\r' not in subject
            and '\n' not in subject
        )
        valid_message = 1 <= len(message) <= 5000

        if not (valid_name and valid_email and valid_subject and valid_message):
            flash('Please provide a valid name, email, topic, and message.', 'danger')
            return redirect(url_for('contact'))

        try:
            mail_server = os.environ['MAIL_SERVER']
            mail_port = int(os.environ['MAIL_PORT'])
            mail_username = os.environ['MAIL_USERNAME']
            mail_password = os.environ['MAIL_PASSWORD']
            use_tls = os.getenv('MAIL_USE_TLS', '').strip().lower() in {
                'true', '1', 'yes', 'on'
            }
            if not all((mail_server, mail_username, mail_password)):
                raise ValueError('SMTP configuration is incomplete.')

            email_message = EmailMessage()
            email_message['From'] = mail_username
            email_message['To'] = mail_username
            email_message['Subject'] = f'Contact form: {subject}'
            email_message['Reply-To'] = email
            email_message.set_content(
                f'Name: {name}\n'
                f'Email: {email}\n'
                f'Topic: {subject}\n\n'
                f'Message:\n{message}'
            )

            with smtplib.SMTP(mail_server, mail_port, timeout=15) as smtp:
                if use_tls:
                    smtp.starttls()
                smtp.login(mail_username, mail_password)
                smtp.send_message(email_message)
        except Exception:
            app.logger.exception('Failed to send contact form email.')
            flash('We could not send your message. Please try again later.', 'danger')
            return redirect(url_for('contact'))

        flash('Your message has been sent successfully.', 'success')
        return redirect(url_for('contact', submitted='1'))

    return render_template('public/contact.html', submitted=submitted)

@app.route('/privacy-policy')
def privacy_policy():
    return render_template('public/legal.html', page='privacy')


@app.route('/terms-and-conditions')
def terms_conditions():
    return render_template('public/legal.html', page='terms')


@app.route('/disclaimer')
def disclaimer():
    return render_template('public/legal.html', page='disclaimer')


@app.route('/cookie-policy')
def cookie_policy():
    return render_template('public/legal.html', page='cookies')

@app.route('/schemes')
def all_schemes():
    return render_template('public/schemes.html')


@app.route('/admin/dashboard')
@login_required
def admin_dashboard():
    forms = FormTemplate.query.order_by(FormTemplate.created_at.desc()).all()
    return render_template('admin/dashboard.html', forms=forms)

@app.route("/admin/forms/<int:form_id>/delete", methods=["POST"])
@login_required
def admin_delete_form(form_id):
    form_obj = FormTemplate.query.get_or_404(form_id)
    db.session.delete(form_obj)
    db.session.commit()
    flash("Format deleted successfully.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route('/superadmin/users', methods=['GET', 'POST'])
@login_required
@super_admin_required
def superadmin_users():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '').strip()

        if User.query.filter_by(email=email).first():
            flash('This email is already registered.', 'danger')
        else:
            new_admin = User(name=name, email=email, role='admin', is_active_user=True)
            new_admin.set_password(password)
            db.session.add(new_admin)
            db.session.commit()
            flash(f'Admin "{name}" created successfully!', 'success')
        return redirect(url_for('superadmin_users'))

    users = User.query.order_by(User.created_at.desc()).all()
    return render_template('superadmin/users.html', users=users)


@app.route('/superadmin/users/toggle/<int:user_id>', methods=['POST'])
@login_required
@super_admin_required
def toggle_user_status(user_id):
    user = db.session.get(User, user_id)
    if not user or user.role == 'super_admin':
        flash('Super Admin status cannot be modified.', 'danger')
        return redirect(url_for('superadmin_users'))

    user.is_active_user = not user.is_active_user
    db.session.commit()
    status_text = 'activated' if user.is_active_user else 'deactivated'
    flash(f'User "{user.name}" has been {status_text}.', 'success')
    return redirect(url_for('superadmin_users'))


@app.route('/superadmin/masters', methods=['GET', 'POST'])
@login_required
@super_admin_required
def superadmin_masters():
    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'add_state':
            state_name = request.form.get('state_name', '').strip()
            state_code = request.form.get('state_code', '').strip().upper()
            if State.query.filter((State.name == state_name) | (State.code == state_code)).first():
                flash('This State or Code already exists.', 'danger')
            else:
                db.session.add(State(name=state_name, code=state_code))
                db.session.commit()
                flash(f'State "{state_name}" added successfully!', 'success')

        elif action == 'add_dept':
            state_id = request.form.get('state_id')
            dept_name = request.form.get('dept_name', '').strip()
            if state_id and dept_name:
                db.session.add(Department(name=dept_name, state_id=int(state_id)))
                db.session.commit()
                flash(f'Department "{dept_name}" added successfully!', 'success')

        return redirect(url_for('superadmin_masters'))

    states = State.query.order_by(State.name.asc()).all()
    return render_template('superadmin/masters.html', states=states)

def generate_unique_slug(title):
    base_slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')
    if not base_slug:
        base_slug = 'form'
    slug = base_slug
    counter = 1
    while FormTemplate.query.filter_by(slug=slug).first():
        slug = f"{base_slug}-{counter}"
        counter += 1
    return slug


@app.route('/api/departments/<int:state_id>')
@login_required
def get_departments_by_state(state_id):
    departments = Department.query.filter_by(state_id=state_id).order_by(Department.name.asc()).all()
    return jsonify([{'id': d.id, 'name': d.name} for d in departments])


@app.route('/admin/upload', methods=['GET', 'POST'])
@login_required
def admin_upload_form():
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        state_id = request.form.get('state_id')
        department_id = request.form.get('department_id')
        language = request.form.get('language', 'Marathi')
        context_info = request.form.get('context_info', '').strip()
        process_steps = request.form.get('process_steps', '').strip()
        required_docs = request.form.get('required_docs', '').strip()
        pdf_file = request.files.get('blank_pdf')

        if not pdf_file or not pdf_file.filename.lower().endswith('.pdf'):
            flash('Please upload a valid PDF file.', 'danger')
            return redirect(url_for('admin_upload_form'))

        unique_filename = f"{uuid.uuid4().hex}_{secure_filename(pdf_file.filename)}"
        pdf_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
        pdf_file.save(pdf_path)

        new_form = FormTemplate(
            title=title,
            slug=generate_unique_slug(title),
            language=language,
            state_id=int(state_id),
            department_id=int(department_id),
            context_info=context_info,
            process_steps=process_steps,
            required_docs=required_docs,
            blank_pdf_filename=unique_filename,
            status='pending',
            created_by=current_user.id
        )
        db.session.add(new_form)
        db.session.commit()

        flash('Form uploaded! Now map the fillable fields on the PDF.', 'success')
        return redirect(url_for('admin_dashboard'))

    states = State.query.order_by(State.name.asc()).all()
    first_state_depts = Department.query.filter_by(state_id=states[0].id).all() if states else []
    return render_template('admin/upload_form.html', states=states, departments=first_state_depts)

@app.route('/admin/map/<int:form_id>', methods=['GET', 'POST'])
@login_required
def admin_map_fields(form_id):
    form = db.session.get(FormTemplate, form_id)
    if not form:
        abort(404)

    if request.method == 'POST':
        fields_data = request.form.get('fields_json', '[]')
        try:
            json.loads(fields_data)
            form.fields_json = fields_data
            db.session.commit()
            flash('Field coordinates saved successfully!', 'success')
        except ValueError:
            flash('Invalid field data format.', 'danger')
        return redirect(url_for('admin_map_fields', form_id=form.id))

    pdf_path = os.path.join(app.config['UPLOAD_FOLDER'], form.blank_pdf_filename)
    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)
    doc.close()

    return render_template('admin/map_fields.html', form=form, total_pages=total_pages)


@app.route('/admin/pdf-page-image/<int:form_id>/<int:page_num>')
@login_required
def pdf_page_image(form_id, page_num):
    form = db.session.get(FormTemplate, form_id)
    if not form:
        abort(404)

    pdf_path = os.path.join(app.config['UPLOAD_FOLDER'], form.blank_pdf_filename)
    doc = pymupdf.open(pdf_path)
    if page_num < 0 or page_num >= len(doc):
        doc.close()
        abort(404)

    page = doc.load_page(page_num)
    pix = page.get_pixmap(dpi=150)
    img_bytes = pix.tobytes("png")
    doc.close()

    return send_file(io.BytesIO(img_bytes), mimetype='image/png')


@app.route('/admin/toggle-verify/<int:form_id>', methods=['POST'])
@login_required
def admin_toggle_verify(form_id):
    form = db.session.get(FormTemplate, form_id)
    if not form:
        abort(404)

    form.status = 'verified' if form.status == 'pending' else 'pending'
    db.session.commit()
    flash(f'Form status updated to "{form.status.title()}".', 'success')
    return redirect(url_for('admin_dashboard'))


@app.route('/form/<int:form_id>')
def form_detail(form_id):
    form = FormTemplate.query.filter_by(id=form_id, status='verified').first_or_404()
    try:
        fields = json.loads(form.fields_json or '[]')
    except Exception:
        fields = []
    return render_template('public/detail.html', form=form, fields=fields)

@app.route('/form/<int:form_id>/generate', methods=['POST'])
def generate_filled_pdf(form_id):
    form = FormTemplate.query.filter_by(id=form_id, status='verified').first_or_404()
    try:
        fields = json.loads(form.fields_json or '[]')
    except Exception:
        fields = []

    pdf_path = os.path.join(app.config['UPLOAD_FOLDER'], form.blank_pdf_filename)
    doc = pymupdf.open(pdf_path)

    fonts_dir = os.path.join(app.root_path, 'static', 'fonts')
    windows_fonts_dir = os.path.join(os.environ.get('WINDIR', ''), 'Fonts')
    kokila_font_path = os.path.join(windows_fonts_dir, 'kokila.ttf')
    if os.path.isfile(kokila_font_path):
        archive = pymupdf.Archive(windows_fonts_dir)
        pdf_font_family = 'Kokila'
        pdf_font_filename = 'kokila.ttf'
    else:
        archive = pymupdf.Archive(fonts_dir)
        pdf_font_family = 'NotoDeva'
        pdf_font_filename = 'NotoSansDevanagari-Regular.ttf'
        app.logger.warning(
            'Kokila font not found in Windows Fonts; using Noto Sans Devanagari for generated PDFs.'
        )

    for idx, field in enumerate(fields):
        page_num = int(field.get('page', 0))
        if page_num < 0 or page_num >= len(doc):
            continue

        page = doc.load_page(page_num)
        page_rect = page.rect

        x_pct = float(field.get('x', 0)) / 100.0
        y_pct = float(field.get('y', 0)) / 100.0
        w_pct = float(field.get('w', 0)) / 100.0
        h_pct = float(field.get('h', 0)) / 100.0

        x0 = x_pct * page_rect.width
        y0 = y_pct * page_rect.height
        x1 = (x_pct + w_pct) * page_rect.width
        y1 = (y_pct + h_pct) * page_rect.height
        box_rect = pymupdf.Rect(x0, y0, x1, y1)

        field_type = field.get('type', 'text')
        input_name = f"field_{idx}"

        if field_type == 'text':
            val = request.form.get(input_name, '').strip()
            if val:
                font_size = float(field.get('font_size', 11))
                safe_val = html.escape(val)
                css = f"""
                @font-face {{
                    font-family: '{pdf_font_family}';
                    src: url('{pdf_font_filename}');
                }}
                body {{
                    font-family: '{pdf_font_family}', sans-serif;
                    font-size: {font_size}pt;
                    color: #000000;
                    margin: 0;
                    padding: 0;
                    line-height: 1.2;
                }}
                """
                text_rect = pymupdf.Rect(x0, y0, x1, max(y1, y0 + font_size + 10))
                page.insert_htmlbox(text_rect, safe_val, css=css, archive=archive, scale_low=0.5)

        elif field_type in ('photo', 'signature'):
            uploaded = request.files.get(input_name)
            if uploaded and uploaded.filename:
                img_bytes = uploaded.read()
                if img_bytes:
                    page.insert_image(box_rect, stream=img_bytes, keep_proportion=True)

    form.download_count = (form.download_count or 0) + 1
    db.session.commit()

    output_buffer = io.BytesIO()
    doc.save(output_buffer)
    doc.close()
    output_buffer.seek(0)

    safe_title = re.sub(r'[\\/*?:"<>|]', '', form.title).strip().replace(' ', '_')
    if not safe_title:
        safe_title = f"Form_{form.id}"
    download_name = f"Self_Declaration_Filled.pdf"

    return send_file(
        output_buffer,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=download_name
    )


@app.route('/form/<int:form_id>/download-blank')
def download_blank_pdf(form_id):
    form = FormTemplate.query.filter_by(id=form_id, status='verified').first_or_404()
    pdf_path = os.path.abspath(os.path.join(app.config['UPLOAD_FOLDER'], form.blank_pdf_filename))

    if not os.path.isfile(pdf_path):
        flash('Blank PDF file not found on server.', 'danger')
        return redirect(url_for('form_detail', form_id=form.id))

    safe_title = re.sub(r'[\\/*?:"<>|]', '', form.title).strip().replace(' ', '_')
    if not safe_title:
        safe_title = f"Form_{form.id}"
    download_name = f"{safe_title}_Blank.pdf"

    return send_file(
        pdf_path,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=download_name
    )

@app.route('/browse')
def browse():
    search_q = request.args.get('q', '').strip()
    state_id = request.args.get('state_id', type=int)
    dept_id = request.args.get('dept_id', type=int)
    language = request.args.get('language', '').strip()

    query = FormTemplate.query.filter_by(status='verified')

    if search_q:
        query = query.filter(FormTemplate.title.ilike(f'%{search_q}%'))
    if state_id:
        query = query.filter_by(state_id=state_id)
    if dept_id:
        query = query.filter_by(department_id=dept_id)
    if language:
        query = query.filter_by(language=language)

    forms = query.order_by(FormTemplate.download_count.desc(), FormTemplate.created_at.desc()).all()
    states = State.query.order_by(State.name.asc()).all()
    departments = Department.query.filter_by(state_id=state_id).order_by(Department.name.asc()).all() if state_id else Department.query.order_by(Department.name.asc()).all()

    return render_template(
        'public/browse.html',
        forms=forms,
        states=states,
        departments=departments,
        search_q=search_q,
        selected_state=state_id,
        selected_dept=dept_id,
        selected_lang=language
    )

@app.route('/formats')
def all_formats():
    q = request.args.get('q', '').strip()
    state_id = request.args.get('state_id', type=int)
    dept_id = request.args.get('dept_id', type=int)
    language = request.args.get('language', '').strip()

    query = FormTemplate.query.filter_by(status='verified')

    if q:
        search_pattern = f"%{q}%"
        query = query.outerjoin(State).outerjoin(Department).filter(
            db.or_(
                FormTemplate.title.ilike(search_pattern),
                State.name.ilike(search_pattern),
                Department.name.ilike(search_pattern)
            )
        )

    if state_id:
        query = query.filter(FormTemplate.state_id == state_id)
    if dept_id:
        query = query.filter(FormTemplate.department_id == dept_id)
    if language:
        query = query.filter(FormTemplate.language.ilike(language))

    forms = query.order_by(FormTemplate.id.desc()).all()
    states = State.query.order_by(State.name).all()
    departments = Department.query.order_by(Department.name).all()

    raw_langs = db.session.query(FormTemplate.language).filter(
        FormTemplate.status == 'verified',
        FormTemplate.language.isnot(None),
        FormTemplate.language != ''
    ).distinct().all()
    languages = [r[0] for r in raw_langs]

    return render_template(
        'public/formats.html',
        forms=forms,
        states=states,
        departments=departments,
        languages=languages,
        q=q,
        selected_state=state_id,
        selected_dept=dept_id,
        selected_language=language
    )


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        seed_initial_data()
    app.run(debug=True)